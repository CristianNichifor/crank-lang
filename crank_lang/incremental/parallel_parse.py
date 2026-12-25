"""Opt-in parallel parsing of the modules of one program, for ModuleLoader(parse_cache=...).

    with ParallelParse(entry, workers=2) as parses:
        loader = ModuleLoader(parse_cache=parses)
        program = loader.discover(entry)

Only parsing moves. The loader still reads, orders, numbers, resolves and checks every module itself,
and asks for each tree where it would have parsed it, so assembly order never depends on scheduling.

A scout follows import lines to guess which modules will be asked for. A guess decides nothing: a tree is
handed out only for the exact path and text the loader asks for, and any other request is parsed here.
A worker never reports a fault. The loader's request for a module that did not parse is parsed again in
this process, so a diagnostic comes from the serial path, at the serial place in the order.

A tree from a worker costs the loader less work than a parse, but arrives later: parse, encode and decode.
So workers take modules a little ahead of the one the loader asked for, and leave it the large ones. If a
tree is not ready the loader parses what nobody has begun. When nothing is left it waits, or parses the
module here too if that looks sooner.

Workers are forked and leave trees in memory shared with the loader, never waiting for a reader. Without
fork, with other threads running, with one usable CPU or for a small program there are no workers, and
every parse is serial. A worker that is stopped is killed after a while, and its module is parsed here.
"""
import gc
import marshal
import mmap
import os
import re
import select
import signal
import struct
import sys
import tempfile
import time

from crank_lang.frontend import frontend
from crank_lang.frontend.error_handlers import BUILTIN_FAILURES
from crank_lang.frontend.frontend import Fault, Node, StaticTable, Token, Ty
from crank_lang.frontend.modules import (COMPILER_MODULES, PRELUDE_MODULES, ModuleLoader, _parse_module, bundled_core,
                                         file_target)
from crank_lang.semantics.affine import Affine
from crank_lang.support import parallel_budget
from crank_lang.support.parallel_budget import budget

MAX_WORKERS = 8
# Smaller programs are parsed serially. Measured on 4 CPUs (tools/bench/parallel_parse.py): programs of 160 KB
# gained 4 to 13 %, or lost 5 % with one worker; one of 330 KB gained with any number of workers that had a CPU.
MIN_BYTES = 200_000
# A module this large that is also more than an even share of the source is left to the loader: a worker
# would hold it back for the length of its encoding, with nothing left to do meanwhile.
LARGE_BYTES = 64_000
# Seconds per byte of a parse until this load has timed one, and what a worker's parse and encode, and the
# decode here, cost relative to it (tools/bench/parallel_parse.py). They choose who parses and nothing else.
_PARSE_RATE, _REMOTE_COST, _DECODE_COST = 5e-7, 2.2, 0.4
# Address space for the trees of each worker: at least, and per byte of source, where trees need 5 to 11. Only pages
# that are written take memory, and a tree that does not fit is parsed by the loader.
TREE_SPACE = 1 << 20, 32
# Python frames a speculative parse may use. A tree is handed out only where the serial parse would have
# had at least as many, so nesting that is E003 in the serial order is never accepted here.
FRAMES = 400
_SLACK = 40
# What parsing leaves behind besides the tree: later passes run only for forms that some module spelled.
_LATCHES = (frontend._TASK_FORMS_PARSED, frontend._ERROR_TEXT_PARSED,
            frontend._ERROR_INCLUDE_PARSED, frontend._ESCAPING_PARSED)
# Begins with a literal, which is searched for much faster than a line start.
_IMPORT = re.compile(r'import[ \t]+(?:"([^"\n]+)"|([A-Za-z_][\w.]*)[ \t]*\.[ \t]*\{)')
# A finished module: number, latches, and the place of its tree in the memory of the worker.
_FRAME = struct.Struct("<IIQQ")
# The claim table: the module the loader asked for last, a byte for each module that tells who claimed it (0: nobody,
# LOADER, or the number of the worker from 1), then when it was claimed.
_ASKED, _TIME = struct.Struct("<Q"), struct.Struct("<d")
# How far ahead of the loader a worker begins: the loader reaches nearer modules before their trees are ready.
LEAD = 2
LOADER = 255
_ATOMS = frozenset({str, int, bool, float, bytes, type(None)})
_TOKEN, _NODE, _LIST, _DICT, _BUILT = range(5)
_TY, _TUPLE, _AFFINE, _TABLE = range(4)


class Unsupported(Exception):
    """A tree holds something this transport does not carry. The module is parsed serially."""


def encode(program):
    """A parse tree as bytes: columns of plain values that refer to other objects by number.

    Every object that is shared in the tree is one object after decode, lists and dictionaries included."""
    seen, tokens, nodes, lists, dicts, built = {}, [], [], [], [], []
    known = seen.get

    def refer(value):
        place = known(id(value))
        if place is not None: return place
        kind = value.__class__
        if kind is Token:
            fields = tuple(value.__dict__.values())
            if len(fields) != 7: raise Unsupported
            place = len(tokens) * 5 + _TOKEN
            tokens.append(fields)
        elif kind is Node: place = len(nodes) * 5 + _NODE; nodes.append(value)
        elif kind is list: place = len(lists) * 5 + _LIST; lists.append(value)
        elif kind is dict: place = len(dicts) * 5 + _DICT; dicts.append(value)
        else:
            # Immutable values are numbered after their parts, so decode builds them in one pass.
            if kind is Ty: made = _TY, (value.name, value.elem, value.size, value.args)
            elif kind is tuple: made = _TUPLE, value
            elif kind is Affine: made = _AFFINE, (value.constant, value.terms, tuple(sorted(value.symbols)))
            elif kind is StaticTable: made = _TABLE, (value.name, value.ty, value.values, value.symbol, value.key)
            else: raise Unsupported(kind.__name__)
            parts, places = [], []
            for at, part in enumerate(made[1]):
                if part.__class__ in _ATOMS: parts.append(part)
                elif kind is Affine:
                    parts.append(part)  # terms and symbols are plain (name, coefficient) data
                else: parts.append(refer(part)); places.append(at)
            place = len(built) * 5 + _BUILT
            built.append((made[0], parts, places))
        seen[id(value)] = place
        return place

    root = refer(program)
    kinds, node_tokens, values, children, attrs = [], [], [], [], []
    plain_lists, reference_lists, plain_dicts = [], [], []
    value_patches, list_patches, dict_patches = ([], []), ([], [], []), ([], [], [])
    at_node = at_list = at_dict = 0
    while True:
        # Referring appends to these tables while they are walked; the walk ends when none grew.
        if at_node < len(nodes):
            for node in nodes[at_node:]:
                fields = node.__dict__
                if len(fields) != 5: raise Unsupported
                kind, token, value, below, held = node.kind, node.token, node.value, node.children, node.attrs
                kinds.append(kind)
                place = known(id(token))
                node_tokens.append(refer(token) if place is None else place)
                if value.__class__ in _ATOMS: values.append(value)
                else:
                    values.append(None)
                    value_patches[0].append(at_node); value_patches[1].append(refer(value))
                if below.__class__ is not list or held.__class__ is not dict: raise Unsupported
                key = id(below)
                place = known(key)
                if place is None:
                    place = seen[key] = len(lists) * 5 + _LIST
                    lists.append(below)
                children.append(place // 5)
                key = id(held)
                place = known(key)
                if place is None:
                    place = seen[key] = len(dicts) * 5 + _DICT
                    dicts.append(held)
                attrs.append(place // 5)
                at_node += 1
        elif at_dict < len(dicts):
            for source in dicts[at_dict:]:
                held = {}
                for key, value in source.items():
                    if key.__class__ not in _ATOMS: raise Unsupported
                    if value.__class__ in _ATOMS: held[key] = value
                    else:
                        held[key] = None  # keeps the place of the key in the order
                        dict_patches[0].append(at_dict); dict_patches[1].append(key); dict_patches[2].append(refer(value))
                plain_dicts.append(held)
                at_dict += 1
        elif at_list < len(lists):
            for value in lists[at_list:]:
                if not value: plain_lists.append([])
                elif _ATOMS.isdisjoint(map(type, value)):
                    plain_lists.append([refer(item) for item in value])
                    reference_lists.append(at_list)
                else:
                    held = []
                    for at, item in enumerate(value):
                        if item.__class__ in _ATOMS: held.append(item)
                        else:
                            held.append(None)
                            list_patches[0].append(at_list); list_patches[1].append(at); list_patches[2].append(refer(item))
                    plain_lists.append(held)
                at_list += 1
        else: break
    # One numbering for all tables, now that their sizes are known.
    sizes = len(tokens), len(nodes), len(lists), len(dicts)
    base = 0, sizes[0], sum(sizes[:2]), sum(sizes[:3]), sum(sizes)
    def number(places): return [base[place % 5] + place // 5 for place in places]
    for at in reference_lists: plain_lists[at] = number(plain_lists[at])
    for _, parts, places in built:
        for at in places: parts[at] = base[parts[at] % 5] + parts[at] // 5
    return marshal.dumps((
        list(zip(*tokens)), kinds, [place // 5 for place in node_tokens], values, children, attrs, plain_lists, plain_dicts,
        built, reference_lists, value_patches[0], number(value_patches[1]),
        list_patches[0], list_patches[1], number(list_patches[2]),
        dict_patches[0], dict_patches[1], number(dict_patches[2]), base[_NODE] + root // 5))


def decode(data):
    """The tree that encode was given, as objects nothing else refers to."""
    (tokens, kinds, node_tokens, values, children, attrs, lists, dicts, built, reference_lists, value_nodes, value_places,
     patched_lists, list_at, list_places, patched_dicts, dict_keys, dict_places, root) = marshal.loads(data)
    pool = list(map(Token, *tokens))
    nodes = list(map(Node, kinds, map(pool.__getitem__, node_tokens), values,
                     map(lists.__getitem__, children), map(dicts.__getitem__, attrs)))
    pool += nodes
    pool += lists
    pool += dicts
    for kind, parts, places in built:
        for at in places: parts[at] = pool[parts[at]]
        if kind == _TY: made = Ty(*parts)
        elif kind == _TUPLE: made = tuple(parts)
        elif kind == _AFFINE: made = Affine(parts[0], parts[1], frozenset(parts[2]))
        else:
            made = object.__new__(StaticTable)
            made.name, made.ty, made.values, made.symbol, made.key = parts
        pool.append(made)
    find = pool.__getitem__
    for at in reference_lists:
        held = lists[at]
        held[:] = map(find, held)
    for at, place in zip(value_nodes, value_places): nodes[at].value = pool[place]
    for held, at, place in zip(patched_lists, list_at, list_places): lists[held][at] = pool[place]
    for held, key, place in zip(patched_dicts, dict_keys, dict_places): dicts[held][key] = pool[place]
    return pool[root]


def _depth():
    frame, depth = sys._getframe(1), 0
    while frame is not None: frame, depth = frame.f_back, depth + 1
    return depth


def _speculate(path, source):
    """(tree or None, latches) of a parse nobody asked for yet. It leaves no trace in this process.

    Not even an error, whatever its type: the serial order may end at an earlier module. If the loader does ask
    for this one, its parse raises the same error again."""
    held, limit = [latch[0] for latch in _LATCHES], sys.getrecursionlimit()
    for latch in _LATCHES: latch[0] = False
    try:
        sys.setrecursionlimit(min(limit, _depth() + FRAMES))
        try: program = _parse_module(path, source)
        except Exception: return None, 0
        return program, sum(latch[0] << at for at, latch in enumerate(_LATCHES))
    finally:
        sys.setrecursionlimit(limit)
        for latch, value in zip(_LATCHES, held): latch[0] = value


def _failure_modules(source):
    """The modules with the enums that the builtins called in source fail with, which no import line names."""
    calls = {}
    for name, (module, *_) in BUILTIN_FAILURES.items(): calls.setdefault(module, []).append(name + "(")
    return [module.replace(".", ":") for module, spelled in sorted(calls.items())
            if any(call in source and re.search(rf"\b{re.escape(call)}", source) for call in spelled)]


def scout(entry, *, target=None, platform=None):
    """[(path, source)] of the modules that loading entry probably reads, in the order it asks for them.

    Import lines, the prelude and the enums of builtins, found without a lexer. What cannot be read or resolved is left for the loader to report."""
    loader = ModuleLoader(target=target, platform=platform)
    entry = loader.real(entry)
    loader._entry = entry
    if loader.target is None: loader.target = file_target(entry) or "native"
    found, stack = {}, [entry]
    while stack:
        path = stack.pop()
        if path in found: continue
        try: source = loader.read_source(path)
        except (OSError, ValueError): continue
        found[path] = source
        names = [found[1] or found[2] for found in _IMPORT.finditer(source)
                 if not source[source.rfind("\n", 0, found.start()) + 1:found.start()].strip(" \t")]
        prelude = ("Equal",) if bundled_core(path) else PRELUDE_MODULES
        names += [PRELUDE_MODULES[name] for name in prelude if name in source and re.search(rf"\b{name}\b", source)]
        names += _failure_modules(source)
        imports = []
        for name in dict.fromkeys(names):
            if name in COMPILER_MODULES: continue
            try: imports.append(loader.real(loader.resolve_import(path, name)))
            except (Fault, OSError, ValueError, KeyError, RuntimeError): continue
        stack.extend(reversed(imports))
    return list(found.items())


def _quota():
    """The CPU limit of the control groups, which the benchmark prints."""
    from crank_lang.ir.parallel_verify import cpu_quota
    return cpu_quota()


def usable_workers(wanted):
    """How many of the wanted workers this process may have beside itself without sharing a CPU."""
    return min(wanted, MAX_WORKERS, budget(wanted + 1) - 1)


class ParallelParse:
    """A parse_cache for one load. Close it, or leave its with block, to end its workers.

    workers bounds the processes besides this one, which parses too whenever it would wait."""
    collect_identities = False

    def __init__(self, entry, *, workers=2, target=None, platform=None, min_bytes=MIN_BYTES):
        if type(workers) is not int or workers < 0: raise ValueError("workers must be a non-negative integer")
        if type(min_bytes) is not int or min_bytes < 0: raise ValueError("min_bytes must be a non-negative integer")
        self.remote = self.ahead = self.serial = self.received_bytes = 0
        self._jobs, self._numbers, self._ready, self._streams, self._children = [], {}, {}, {}, []
        self._readers, self._patience, self._me = [], [], LOADER
        self._lock = self._table = self._poll = None
        self._timed, self._timed_bytes = 0.0, 0
        workers = usable_workers(workers)
        # The size of the entry's closure is not known before the scout, which is a small part of the cost.
        if not workers: return
        try: jobs = scout(entry, target=target, platform=platform)
        except Exception: return  # only a guess: the loader reports what is wrong, in its own order
        workers = min(workers, len(jobs) - 1)
        if workers < 1 or sum(len(source) for _, source in jobs) < min_bytes: return
        self._jobs = jobs
        self._numbers = {str(path): number for number, (path, _) in enumerate(jobs)}
        try: self._start(workers)
        except OSError:
            # No descriptors or processes left: parse serially.
            self.close()
        except BaseException:
            self.close()
            raise

    @property
    def workers(self): return len(self._children)

    def __enter__(self): return self
    def __exit__(self, *_): self.close()

    def _start(self, workers):
        import fcntl
        sizes = [len(source) for _, source in self._jobs]
        share = max(LARGE_BYTES, sum(sizes) // (workers + 1))
        self._lockf = fcntl.lockf
        self._lock = tempfile.TemporaryFile()  # has no name and stays empty
        self._table = mmap.mmap(-1, _ASKED.size + (1 + _TIME.size) * len(sizes))
        self._poll = select.poll()
        flags = mmap.MAP_SHARED | mmap.MAP_ANONYMOUS | getattr(mmap, "MAP_NORESERVE", 0)
        for worker in range(workers):
            memory = mmap.mmap(-1, TREE_SPACE[0] + TREE_SPACE[1] * sum(sizes), flags=flags)
            reader, writer = os.pipe()
            try: child = os.fork()
            except OSError:
                os.close(reader); os.close(writer)
                raise
            if child == 0:
                try:
                    parallel_budget.mark_worker()
                    # Only the loader reads. Without it a write fails and ends the worker.
                    for other in (reader, *self._streams): os.close(other)
                    self._me = worker + 1
                    self._work(writer, memory, share)
                finally: os._exit(0)  # no inherited buffer is written and no exit handler runs twice
            os.close(writer)
            self._children.append(child)
            self._readers.append(reader)
            self._patience.append(parallel_budget.Patience(child))
            self._streams[reader] = memory
            self._poll.register(reader, select.POLLIN)

    def _hold(self):
        """Take the lock of the claim table. False if its holder seems stopped: it is only held for microseconds."""
        pause, end = 1e-5, None
        while True:
            try:
                self._lockf(self._lock, 6)  # LOCK_EX | LOCK_NB
                return True
            except (BlockingIOError, PermissionError): now = time.monotonic()
            if end is None: end = now + parallel_budget.STALL_SECONDS
            elif now >= end: return False
            time.sleep(pause)
            pause = min(2 * pause, 0.005)

    def _abandon(self):
        """End the workers but keep the trees they delivered."""
        for child in self._children:
            # A worker owns nothing but its memory, so it needs no chance to clean up.
            try: os.kill(child, signal.SIGKILL)
            except ProcessLookupError: pass
        for child in self._children:
            try: os.waitpid(child, 0)
            except ChildProcessError: pass
        self._children = []  # these numbers may now belong to other processes

    def _claim(self, first=None, share=0):
        """Take the next module nobody has, from first on for the loader; None if there is none.

        A worker passes no first: it begins ahead of the loader and skips modules longer than share.
        The lock belongs to a process and goes with it, so a killed worker cannot keep it."""
        if self._table is None: return None
        table, total = self._table, len(self._jobs)
        if not self._hold():
            if first is None: return None  # this worker ends, and the loader deals with the stopped one
            self._abandon()  # the lock went with its holder, and nobody is left to share the table with
        try:
            if first is None: number = _ASKED.unpack_from(table)[0] + LEAD
            else:
                number = first
                _ASKED.pack_into(table, 0, first)
            while number < total:
                at = table.find(b"\0", _ASKED.size + number, _ASKED.size + total)
                if at < 0: return None
                number = at - _ASKED.size
                if first is not None or len(self._jobs[number][1]) <= share:
                    table[at] = self._me
                    _TIME.pack_into(table, _ASKED.size + total + _TIME.size * number, time.monotonic())
                    return number
                number += 1
            return None
        finally: self._lockf(self._lock, 8)  # LOCK_UN

    def _work(self, writer, memory, share):
        gc.disable()
        place = 0
        while (number := self._claim(share=share)) is not None:
            program, latches = _speculate(*self._jobs[number])
            data = b""
            if program is not None:
                try: data = encode(program)
                except Exception: pass  # the loader parses it
            if place + len(data) > len(memory): data = b""
            memory[place:place + len(data)] = data
            # Shorter than PIPE_BUF, so it arrives whole, and only after the tree is there.
            os.write(writer, _FRAME.pack(number, latches, place, len(data)))
            place += len(data)

    def _receive(self, wait):
        """Take what the workers have finished, after waiting up to this many seconds for something. False if nothing came."""
        events = self._poll.poll(wait * 1000)
        for reader, _ in events:
            memory, data = self._streams[reader], os.read(reader, _FRAME.size * 128)
            if not data:
                self._poll.unregister(reader)
                del self._streams[reader]
                os.close(reader)
                continue
            for number, latches, place, size in _FRAME.iter_unpack(data):
                self._ready[number] = (memory, place, size), latches
            self._patience[self._readers.index(reader)].answered()
        return bool(events)

    def _await(self, number):
        """Wait for the module a worker has begun. False if that worker ended or was given up."""
        worker = self._table[_ASKED.size + number] - 1
        while number not in self._ready:
            if not 0 <= worker < len(self._readers) or self._readers[worker] not in self._streams: return False
            left = self._patience[worker].left()
            if not self._receive(left) and not left:
                # Stopped, not slow. Killed, or it would hold up the end of this load as well.
                os.kill(self._children[worker], signal.SIGKILL)
                return False
        return True

    def _sooner_here(self, number):
        """Whether a parse here probably ends before the one a worker has begun, with its decode."""
        rate = self._timed / self._timed_bytes if self._timed_bytes else _PARSE_RATE
        cost = len(self._jobs[number][1]) * rate
        began, = _TIME.unpack_from(self._table, _ASKED.size + len(self._jobs) + _TIME.size * number)
        return began + (_REMOTE_COST + _DECODE_COST - 1) * cost > time.monotonic()

    def parse(self, path, source):
        """The tree of source, which the caller may change. Raises what a serial parse raises."""
        number = self._numbers.pop(str(path), None)
        if (number is not None and self._jobs[number][1] == source
                and sys.getrecursionlimit() - _depth() >= FRAMES + _SLACK):
            self._receive(0)
            while number not in self._ready:
                claimed = self._claim(number)
                if claimed == number: break
                if claimed is not None:
                    self._ready[claimed] = _speculate(*self._jobs[claimed])
                    self._receive(0)
                elif self._sooner_here(number) or not self._await(number): break
            tree, latches = self._ready.pop(number, (None, 0))
            if tree.__class__ is tuple:
                memory, place, size = tree
                tree = None
                if size:
                    with memoryview(memory) as whole, whole[place:place + size] as data: tree = decode(data)
                    self.remote += 1
                    self.received_bytes += size
            elif tree is not None: self.ahead += 1
            if tree is not None:
                for at, latch in enumerate(_LATCHES):
                    if latches >> at & 1: latch[0] = True
                return tree
        self.serial += 1
        # The frame of this method is not there in a load without it. Give it back, so that nesting past
        # the limit is E003 for the same source and at the same token.
        limit = sys.getrecursionlimit()
        sys.setrecursionlimit(limit + 1)
        started = time.monotonic()
        try: return _parse_module(path, source)
        finally:
            sys.setrecursionlimit(limit)
            self._timed += time.monotonic() - started
            self._timed_bytes += len(source)

    def parse_with_item_docs(self, path, source, item_docs):
        """Documentation needs the comments of the source, which are not transported."""
        self.serial += 1
        limit = sys.getrecursionlimit()
        sys.setrecursionlimit(limit + 1)  # as in parse
        try: return _parse_module(path, source, item_docs=item_docs), None
        finally: sys.setrecursionlimit(limit)

    def close(self):
        """End the workers. Later requests are parsed serially."""
        for reader in self._streams: os.close(reader)
        if self._lock is not None: self._lock.close()
        if self._table is not None: self._table.close()
        self._abandon()
        self._readers, self._patience = [], []
        self._lock = self._table = self._poll = None
        self._jobs, self._numbers, self._ready, self._streams, self._children = [], {}, {}, {}, []
