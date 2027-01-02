"""The C text of a store's program: the changed functions are emitted, the kept text of the rest is used again.

docs/design/private-edit-design.md, slice 4. Off by default: keep(store) turns it on for one store that keeps
its lowered modules (program_join.keep), and emit(store) is one request. Native watch configures its emitter
with the same options as a fresh build before asking an Emission to generate C.

Nothing here writes C. The program is program_join.join(store), the emitter is CBackend, and the kept text
is that of emission_fragments: a _Fragment holds the text of one function with its helpers, the types it spelled and
the runtime parts it turned on, under the function's name, signature and content, with the content of each
function that its emission read. The emitter's environment and _FragmentRecorder._program_facts() hold what
a text may read of the program besides: when one of them differs, every text is emitted again.

What a kept module adds is the identity of its functions. A module that was not lowered again has the same
function objects, which nothing writes into (program_join). So such a function is its own key: its content
is not walked to find it again, and neither are the walks that emitted_c keeps by content (the survey of the
setup, regions, linkage facts). A function that the emitter made for one request (a copy without an unused
arena) has no identity that lasts, and is known by its content as in a CEmissionSession. Unchanged
record declarations also keep their digests by identity. The ordered names and digests of all records
remain part of every fragment's environment.

emitted_c compares the symbols, the external functions, the passed parameters and the declarations of the
whole program, so one function more emits every text again, and it keeps no text of a function that names a
task. Here each of these is a fact of one function that a text read (_Recorder): the tables of the emitter
record the names that a body asks for, the table of functions records as well whether a name exists, and an
answer that the emitter keeps from one body for the next (result_bounds) brings what making it read.

A function is emitted again, never guessed: REASONS counts why. Everything after the bodies (runtime parts,
types, tables, helpers, linkage, units, manifest) is made again for every request from the texts, as
generate() makes it for a clean build. Name scans of the runtime, definitions, shared signatures and entry
can be reused when their complete text agrees and no entry of the table of names that changed concerns them.
After more than NAME_CHANGES changed entries every text is scanned again. The two targets' layout
assertions depend on the concrete type, its spelling and the complete record environment.
"""
from collections import Counter, namedtuple
from functools import cache, cached_property
import zlib
from sys import getsizeof, version_info
from itertools import count
from types import MappingProxyType
from weakref import ref

from crank_lang.backends.c.backend import CBackend, CTYPES
from crank_lang.backends.c.emission_fragments import CEmission, _MarkerFacts, _EmissionTransaction, _FragmentRecorder, _FunctionContents, _ObservedFunctions, _content, _declaration_content
from crank_lang.incremental import program_join
from crank_lang.support.compiler_profile import active

REASONS = Counter()  # why a function was emitted; "kept" for one that was not
FORGET = set()       # for tests that must fail: "dependencies", "selections", "types", "facts", "content"


PACK = True
SIGNATURE_BYTES = 128 << 10  # non-scalar type requests, spellings and declarations
LAYOUT_BYTES = 384 << 10  # assertion lines shared by module.c and the native units
SUPPORT_BYTES = 512 << 10  # runtime and definition strings and the sets of names they mention
PLAIN_BYTES = 1 << 20  # per store, for reused bodies that can skip compression and decompression
CALL_GRAPH_BYTES = 256 << 10  # adjacency maps and their ordered input rows
NAME_CHANGES = 16  # entries of the table of names that may differ before every text is scanned again
_SERIAL = count(1)  # one number for each kept function object of this process
_UNKNOWN = object()  # a content that was not walked yet


_SignatureTypes = namedtuple("_SignatureTypes", "facts roots spellings declarations size")


def _signature_snapshot(facts, roots, spellings, declarations):
    """Charge the retained object graph once per identity, including nested types."""
    from crank_lang.frontend.frontend import Ty

    # Keep one representative of an equal type, even if every parameter
    # arrived with its own Ty. The spelling table already has these keys.
    keys = {ty: ty for ty in spellings}
    saved = _SignatureTypes(facts, tuple(keys[ty] for ty in roots), spellings.copy(), declarations.copy(), 0)
    size = getsizeof(saved) + getsizeof(SIGNATURE_BYTES)
    pending, seen = list(saved[:-1]), set()
    while pending:
        item = pending.pop()
        if id(item) in seen: continue
        seen.add(id(item))
        size += getsizeof(item)
        if size > SIGNATURE_BYTES: return None
        kind = type(item)
        if kind is Ty:
            pending.append(vars(item))
        elif kind is dict:
            pending.extend(item)
            pending.extend(item.values())
        elif kind is tuple:
            pending.extend(item)
        elif kind not in (str, bytes, int, bool, type(None)):
            return None  # An unfamiliar representation needs its own accounting.
    return saved._replace(size=size)


class KeptC:
    """What a store keeps between two requests for C text. Replaced as a whole when a request has succeeded."""
    __slots__ = ("fragments", "environment", "named", "names", "support", "facts", "digests", "records", "layouts", "emitted", "calls", "signature_types")

    def __init__(self):
        self.fragments, self.environment, self.facts = {}, None, None
        # emitted_c keeps the names that a text refers to under the whole text, the runtime's included. Here they are
        # beside the fragment, found with the C names of `named` (_name_changes): the text itself is held once.
        self.named, self.names, self.support = None, {}, {}
        self.digests = {}  # id of a kept function -> (that function, (its number, False), the walk of its content); it holds the function, so the id is its own
        self.records = {}  # name -> (weak reference to the record, digest of its lowered declaration)
        self.signature_types = None  # type tables at the end of signatures, before any body
        self.layouts = {}  # type -> (C name, wasm32 lines, native64 lines, size)
        self.calls = None  # ordered call sites, immutable maps and optional cycle members
        self.emitted = ()  # (file, function) of each body that the last request emitted


# Only used for process-local bodies beyond PLAIN_BYTES. Zstandard frames
# carry their own magic, distinct from a zlib header.
_ZSTD_FRAME = bytes.fromhex("28 b5 2f fd")


@cache
def _zstd():
    # Keep ordinary builds and smaller stores off the optional import path.
    if version_info >= (3, 14):
        try:
            from compression import zstd
            return zstd
        except ImportError:
            pass
    return None


def packed(text):
    if not PACK: return text
    data = text.encode("utf-8")
    codec = _zstd()
    if codec is None: return zlib.compress(data, 1)
    param = codec.CompressionParameter
    return codec.compress(data, options={param.compression_level: 1, param.checksum_flag: 1})


def _inflate(data):
    if data.startswith(_ZSTD_FRAME):
        codec = _zstd()
        if codec is None: raise ValueError("Missing Zstandard decoder for a kept C body")
        return codec.decompress(data)
    return zlib.decompress(data)


def unpacked(text): return _inflate(text).decode("utf-8") if type(text) is bytes else text


def _name_changes(before, now):
    """(what the entries that left the table answered, the C names that entered it), or None if too many differ.

    An entry with another answer both left and entered."""
    if before is None or abs(len(before) - len(now)) > NAME_CHANGES: return None
    if before == now: return frozenset(), ()
    left, entered = before.items() - now.items(), now.items() - before.items()
    if len(left) + len(entered) > NAME_CHANGES: return None
    return frozenset(answer for _, answer in left), tuple(name for name, _ in entered)


def _names_hold(text, names, changes):
    """Whether the names found in text by the table before are those that the table now finds.

    A name that is no substring of the text is no word of it. A longer word that
    contains the name only costs a scan."""
    left, entered = changes
    return left.isdisjoint(names) and not any(name in text for name in entered)


def _record_entries(records, previous):
    """Reuse a digest only for the same immutable lowered declaration.

    Task marks and re-lowering produce new nodes, even for an unchanged
    name. Weak references let intervening IR-only edits retire old records.
    """
    entries = {}
    for name, record in records.items():
        entry = previous.get(name)
        if entry is None or entry[0]() is not record:
            content = _content(_declaration_content(record))
            if content is None: return None
            entry = ref(record), content[0]
        entries[name] = entry
    return entries


def _kept_content(function):
    return _content(_declaration_content(function), inline_declaration=True)


class _Contents(_FunctionContents):
    """_FunctionContents in which a function of a kept module is known by itself, and any other by its content."""
    __slots__ = ("joined", "prior", "named", "records", "prior_calls", "calls", "_record_table", "_declarations", "_cleanup_key", "setup_profile")

    def __init__(self, previous, held, functions):
        super().__init__(previous)
        self.digests = dict(held.digests)
        # program_join already indexes the original functions by name.
        # An emitter copy can have the same name but never the same identity.
        self.setup_profile = None
        self.joined = functions
        self.prior_calls, self.calls = held.calls, None
        self.prior = held.digests
        self.named = None
        self.records = held.records
        self._record_table = self._declarations = self._cleanup_key = None

    def call_graph(self, backend, sites):
        """Reuse only when every ordered edge, including repeated calls, agrees."""
        rows = tuple(sites)
        prior = self.prior_calls
        if prior is not None and prior[0] == rows:
            self.calls = prior
            if prior[2] is not None:
                backend.mutual_recursion = prior[2]
            return prior[1]
        maps = backend._index_calls(rows)
        # Site tuples and names are already held by linkage facts. Bound
        # the extra row and adjacency storage even for dense graphs.
        size = getsizeof(rows) + sum(map(getsizeof, rows))
        for table in maps:
            size += getsizeof(table)
            for name, edges in table.items():
                # The index needs iteration and membership only. A tuple
                # avoids a hash table for short lists on both sides of
                # sparse graphs. Keep high fan-out membership constant time.
                frozen = table[name] = tuple(edges) if len(edges) <= 4 else frozenset(edges)
                size += getsizeof(frozen)
                if size > CALL_GRAPH_BYTES: return maps
        if size > CALL_GRAPH_BYTES: return maps
        graph = tuple(map(MappingProxyType, maps))
        self.calls = rows, graph, None, size
        return graph

    def declarations(self, records):
        """Share ordered digests between setup, body replay and linkage in one request.

        Pruning may replace the IR while keeping its immutable record table.
        A different table, even with the same names, needs its own ordered walk.
        """
        if self._record_table is not records:
            entries = _record_entries(records, self.records)
            if entries is None: return None
            self.records = entries
            self._declarations = [(name, entry[1]) for name, entry in entries.items()]
            self._record_table, self._cleanup_key = records, None
        return self._declarations

    def cleanup_key(self, records):
        """Cleanup reachability also reads nested fields and the selected drop functions."""
        declarations = self.declarations(records)
        if declarations is None: return None
        if self._cleanup_key is None:
            key = _content(tuple(declarations))
            if key is None: return None
            self._cleanup_key = key[0]
        return self._cleanup_key

    def digest(self, function):
        known = self.digests.get(id(function))
        if known is None or known[0] is not function:
            if self.joined.get(function.value) is function: known = self._kept(function)
            else:
                # Made by the emitter for this request. A text that names a task is kept like any other: _Recorder.
                walk = _content(_declaration_content(function))
                known = function, walk and (walk[0], False)
            self.digests[id(function)] = known
        return known[1]

    def _kept(self, function):
        """The entry of a function that a module holds now. One of a module that was lowered again keeps the number of
        the function of that name before it when their contents are equal: then one module is walked, and what read it stays."""
        # Only a new joined object needs to find its predecessor by name.
        if self.named is None:
            self.named = {entry[0].value: entry for entry in self.prior.values() if len(entry) == 3}
        before = self.named.get(function.value)
        if before is None: return function, (next(_SERIAL), False), _UNKNOWN
        # The previous generation may still be published if this request fails.
        previous = before[2]
        profile = self.setup_profile
        if profile is not None:
            from time import perf_counter_ns
            start = perf_counter_ns()
        if previous is _UNKNOWN:
            previous = _kept_content(before[0])
            if profile is not None:
                profile.add_counter("prior declaration ns", perf_counter_ns() - start)
                profile.add_counter("prior declarations")
                start = perf_counter_ns()
        walk = _kept_content(function)
        if profile is not None:
            profile.add_counter("current declaration ns", perf_counter_ns() - start)
            profile.add_counter("current declarations")
        same = walk is not None and walk == previous or "content" in FORGET
        return function, before[1] if same else (next(_SERIAL), False), walk


# What a text reads of the program besides the functions themselves, each under (kind, name of a function):
# a text depends on the answers that its emission asked for, never on a whole table.
_SYMBOL, _EXTERNAL, _VOID, _WORD, _PASSED = "symbol", "external", "void result", "word result", "passed"


def _whole(name):
    """dict.name as a read of the whole table."""
    def operation(self, *arguments):
        self._all()
        return getattr(dict, name)(self, *arguments)
    return operation


def _refused(name):
    def operation(self, *arguments, **named):
        raise TypeError(f"{type(self).__name__}.{name}: the emitter reads this table in a way that is not recorded")
    return operation


class _Recorded:
    """For a dict of the emitter: every read that is not of one name is a read of the whole, and nothing writes."""
    __slots__ = ()
    for _name in ("__iter__", "__len__", "__eq__", "__ne__", "__or__", "__ror__", "__reversed__", "__repr__", "keys", "values", "items", "copy"):
        locals()[_name] = _whole(_name)
    for _name in ("__setitem__", "__delitem__", "__ior__", "pop", "popitem", "setdefault", "update", "clear"):
        locals()[_name] = _refused(_name)
    del _name
    __hash__ = None


class _Functions(_Recorded, _ObservedFunctions):
    """_ObservedFunctions that records as well whether a name exists."""
    __slots__ = ()

    def _all(self): self.whole = True

    def __contains__(self, name):
        self.read[name] = None
        return dict.__contains__(self, name)

    def get(self, name, default=None):
        self.read[name] = None
        return dict.get(self, name, default)


class _Table(_Recorded, dict):
    """A table of the emitter by function name (function_symbols, _passed_buffers), recording each name asked."""
    __slots__ = ("observed", "kind")

    def _all(self): self.observed().whole = True

    def __getitem__(self, name):
        self.observed().read[self.kind, name] = None
        return dict.__getitem__(self, name)

    def get(self, name, default=None):
        self.observed().read[self.kind, name] = None
        return dict.get(self, name, default)

    def __contains__(self, name):
        self.observed().read[self.kind, name] = None
        return dict.__contains__(self, name)


class _Names:
    """A set of function names of the emitter (external_functions, typed results) that answers for one name and records it.

    It is no set: an operator or a method of sets is a TypeError or an AttributeError, never an unrecorded read."""
    __slots__ = ("names", "observed", "kind")
    __hash__ = None

    def __contains__(self, name):
        self.observed().read[self.kind, name] = None
        return name in self.names

    def __iter__(self):
        self.observed().whole = True
        return iter(self.names)

    def __len__(self):
        self.observed().whole = True
        return len(self.names)

    def __eq__(self, other):
        self.observed().whole = True
        return self.names == (other.names if type(other) is _Names else other)


class _Memo(_Recorded, dict):
    """An answer that the emitter keeps for the next body (result_bounds): who takes it has read what making it read.

    It is asked with `in`, filled with [name] = and read with [name]; anything else is a read of the whole or refused."""
    __slots__ = ("observed", "reads", "open")

    def _all(self): self.observed().whole = True
    get = _refused("get")

    def __getitem__(self, name):
        read, whole = self.reads[name]
        observed = self.observed()
        if "memo" not in FORGET: observed.read.update(dict.fromkeys(read))
        observed.whole = observed.whole or whole
        return dict.__getitem__(self, name)

    def __contains__(self, name):
        observed = self.observed()
        if dict.__contains__(self, name):
            read, whole = self.reads[name]
            if "memo" not in FORGET: observed.read.update(dict.fromkeys(read))
            observed.whole = observed.whole or whole
            return True
        self.open.append((name, observed.read, observed.whole))
        observed.read, observed.whole = {}, False
        return False

    def __setitem__(self, name, value):
        observed = self.observed()
        self.reads[name] = (), True  # made without having been asked for: read by nobody that is known
        while self.open:
            opened, read, whole = self.open.pop()
            inner, inner_whole = observed.read, observed.whole
            read.update(inner)
            observed.read, observed.whole = read, whole or inner_whole
            if opened == name:
                self.reads[name] = tuple(inner), inner_whole
                break
        dict.__setitem__(self, name, value)


class _Recorder(_FragmentRecorder):
    """_FragmentRecorder whose texts depend on facts of single functions, with the reason for each emission.

    emitted_c compares the symbols, the external functions, the passed parameters and the declarations of the
    whole program, so one function more emits every text again. Here the emitter's tables record each name that
    a body asks for, and the answers are dependencies of its text beside the functions that it read. The modes
    stay in the environment, and the types and names of the program in the facts, as a whole."""

    records_function_tables = True
    function_table = _Functions

    def __init__(self, backend, held, contents):
        super().__init__(backend, held.fragments, held.environment, contents)
        self.emitted_functions, self.reason, self.tables = [], None, None
        # Only a hit needs its own text here. A newly captured fragment
        # already holds plain text and cannot reuse an old name lookup.
        self.reused = {}  # key of a hit -> its unpacked text
        self.support = ()
        self.previous_layouts, self.layout_types, self.layout_hits = held.layouts, (), 0
        self.previous_types, self.signature_types = held.signature_types, None
        self.signature_facts, self.signature_hits = _UNKNOWN, 0
        self.previous_records = held.records
        self.records = {}
        self.shared = {}  # dependency pairs interned by the bodies rewritten this request

    def signature_headers(self):
        """Recompute every ABI decision, but replay an identical declaration prefix.

        The outer spelling requests include passed buffer elements and implicit
        context parameters. Their nested declarations depend on records and
        stable names, covered by the same program facts as fragment replay.
        Never import a type mentioned only in a previous body or removed header.
        """
        backend = self.backend
        functions = backend.ir.functions.values()
        if FORGET or not SIGNATURE_BYTES or backend.types or backend.ctype_spellings:
            return [backend.signature(fn) for fn in functions]
        self.signature_facts = self._program_facts()
        if self.signature_facts is None:
            return [backend.signature(fn) for fn in functions]
        prior = self.previous_types
        if prior and (prior.facts != self.signature_facts or prior.size > SIGNATURE_BYTES):
            prior = None
        roots = []

        def rebuild():
            nonlocal prior
            prior = None
            for ty in roots: backend.ctype(ty)

        def spell(ty):
            scalar = CTYPES.get(ty.name)
            if scalar is not None: return scalar
            if prior and (len(roots) == len(prior.roots) or prior.roots[len(roots)] != ty):
                rebuild()
            roots.append(ty)
            return prior.spellings[ty] if prior else backend.ctype(ty)

        headers = [backend.signature(fn, spell) for fn in functions]
        if prior and (len(roots) != len(prior.roots) or backend.types or backend.ctype_spellings):
            rebuild()
        if prior:
            # Bodies and their helpers extend only the request's own tables.
            backend.ctype_spellings.update(prior.spellings)
            backend.types.update(prior.declarations)
            self.signature_hits = len(prior.declarations)
            self.signature_types = prior
        elif roots:
            self.signature_types = _signature_snapshot(self.signature_facts, roots, backend.ctype_spellings, backend.types)
        return headers

    def reuse_layouts(self, types):
        """Prime only the current types, after the emitter has fixed all C names.

        A nested field can change offsets without changing the enclosing
        declaration's text. Require the full program facts of the fragments.
        """
        if self.environment is None or FORGET: return
        backend = self.backend
        self.layout_types = types
        if self.environment != self.previous_environment or not self.previous_layouts: return
        for ty in self.layout_types:
            entry = self.previous_layouts.get(ty)
            if entry is None or entry[0] != backend.ctype(ty): continue
            backend.layout_assertion_lines[ty, "wasm32"] = entry[1]
            backend.layout_assertion_lines[ty, "native64"] = entry[2]
            self.layout_hits += 1

    def keep_layouts(self):
        """Charge both targets together. Skip a large type without evicting smaller ones."""
        kept, remaining = {}, LAYOUT_BYTES
        backend = self.backend
        for ty in self.layout_types:
            wasm = backend.layout_assertion_lines[ty, "wasm32"]
            native = backend.layout_assertion_lines[ty, "native64"]
            entry = self.previous_layouts.get(ty)
            if entry is None or wasm is not entry[1] or native is not entry[2]:
                spelling = backend.ctype(ty)
                size = (getsizeof(ty) + getsizeof(spelling) + getsizeof(wasm) + getsizeof(native)
                        + sum(map(getsizeof, wasm)) + sum(map(getsizeof, native)))
                entry = spelling, wasm, native, size
            if entry[3] <= remaining:
                remaining -= entry[3]
                kept[ty] = entry
        return kept

    def keep_support(self, runtime, definitions, signatures=(), entry=None):
        """Share one text budget across support scans, never retaining unpacked bodies."""
        if self.environment is None: return
        self.support = (runtime, *definitions, *signatures)
        if entry is not None: self.support += (entry,)

    # Hits and dependency misses already have the exact key. Only a
    # missing key needs this index, after any environment change.
    @cached_property
    def known(self):
        return {key[0]: key for key in self.previous}

    def _dependencies(self, key, dependencies):
        # The new body has already recorded all its reads. Share storage
        # with the same caller without walking unrelated fragments.
        if not dependencies: return ()
        if self.previous:
            prior = self.previous.get(key)
            if prior is None:
                prior = self.previous.get(self.known.get(key[0]))
            if prior is not None:
                if prior.dependencies == dependencies: return prior.dependencies
                for pair in prior.dependencies: self.shared.setdefault(pair, pair)
        shared = self.shared
        return tuple(shared.setdefault(pair, pair) for pair in dependencies)

    def _program_facts(self):
        if self.signature_facts is not _UNKNOWN: return self.signature_facts
        backend, ir = self.backend, self.backend.ir
        if (backend.audit_ir or backend.trap_reports or backend.release_reports
                or backend.debug_lines or backend.no_trap or backend.memory_limit is not None
                or backend.provider_enabled or backend.task_file_pair_experiment
                or ir.foreign_functions or ir.native_providers or ir.exports):
            REASONS["a mode that keeps no text"] += 1
            return None
        if "facts" in FORGET: return ()
        if isinstance(self._contents, _Contents):
            declarations = self._contents.declarations(ir.records)
            if declarations is None: return None
            self.records = self._contents.records
        else:
            entries = _record_entries(ir.records, self.previous_records)
            if entries is None: return None
            self.records = entries
            declarations = [(name, entry[1]) for name, entry in entries.items()]
        # Compare declaration order and all program-wide facts on every edit.
        facts = _content((declarations, ir.closure_environments, sorted(ir.must_consume),
                          sorted(ir.must_close), ir.module_names, ir.made_names))
        return facts and (facts[0],)

    def set_environment(self, environment):
        super().set_environment(environment)
        self.changed = self.environment is not None and self.previous_environment is not None and self.previous_environment != self.environment
        if self.changed:
            # Which one says where to look; every text is emitted again whichever it was.
            REASONS["a fact of the program changed: " + ("a mode" if self.previous_environment[0] != self.environment[0] else "types, closures or names")] += 1
        if self.environment is None: return
        backend = self.backend
        def current(): return self._functions
        self.tables = plain = {_SYMBOL: backend.function_symbols, _PASSED: backend._passed_buffers, _EXTERNAL: backend.external_functions,
                               _VOID: backend.typed_void_results, _WORD: backend.typed_word_results}
        for attribute, kind in (("function_symbols", _SYMBOL), ("_passed_buffers", _PASSED)):
            table = _Table(plain[kind])
            table.observed, table.kind = current, kind
            setattr(backend, attribute, table)
        for attribute, kind in (("external_functions", _EXTERNAL), ("typed_void_results", _VOID), ("typed_word_results", _WORD)):
            names = _Names()
            names.names, names.observed, names.kind = plain[kind], current, kind
            setattr(backend, attribute, names)
        memo = backend.__dict__["result_bounds"] = _Memo(backend.__dict__.get("result_bounds", ()))
        memo.observed, memo.reads, memo.open = current, {name: ((), True) for name in dict.keys(memo)}, []

    def restore(self):
        """After the bodies: the emitter has its own tables again, which the rest of generate() reads as a whole."""
        if self.tables is None: return
        backend, plain = self.backend, self.tables
        backend.function_symbols, backend._passed_buffers, backend.external_functions = plain[_SYMBOL], plain[_PASSED], plain[_EXTERNAL]
        backend.typed_void_results, backend.typed_word_results = plain[_VOID], plain[_WORD]
        self.tables = None

    def _fact(self, kind, name):
        plain = self.tables[kind]
        if kind is _SYMBOL: return plain.get(name)
        if kind is not _PASSED: return name in plain
        # The bindings are those of one lowering of the function: their places among its parameters are what a text reads.
        bindings, function = plain.get(name, ()), dict.get(self._functions, name)
        return tuple(at for at, parameter in enumerate(function.attrs["params"]) if parameter.attrs["binding"] in bindings) if bindings else ()

    def _digest(self, name):
        # The emitter's read-only tables are fixed for the duration of this
        # recorder. A new request starts with no answers, even for kept bodies.
        found = self._digests.get(name, _UNKNOWN)
        if found is _UNKNOWN:
            if type(name) is tuple:
                found = self._fact(*name), False
            else:
                function = dict.get(self._functions, name)
                found = (None, False) if function is None else self._contents.digest(function)
            self._digests[name] = found
        return found

    # Only the separate profiling replay enables per-lookup clocks.
    clock = None
    validation_ns = decompression_ns = compressed_hits = 0
    zstd_hits = packed_bytes = 0

    def lookup(self, function, signature):
        clock = self.clock
        if clock: start = clock()
        found = super().lookup(function, signature)
        if clock: self.validation_ns += clock() - start
        if found is not None:
            REASONS["kept"] += 1
            if clock and type(found.text) is bytes:
                start = clock()
                text = unpacked(found.text)
                self.decompression_ns += clock() - start
                self.compressed_hits += 1
                self.zstd_hits += found.text.startswith(_ZSTD_FRAME)
                self.packed_bytes += len(found.text)
            else:
                text = unpacked(found.text)
            self.reused[self._hit_key] = text
            return found if text is found.text else type(found)(text, found.helpers, found.uses_process, found.uses_network, found.markers)
        name = function.value
        if self.environment is None: reason = "a mode that keeps no text"
        elif self._changed_dependency is not None:
            kind = self._changed_dependency
            reason = "a function that it read changed" if type(kind) is str else f"a fact that it read changed: {kind[0]}"
        # A miss with canonical content already has the complete key in
        # _pending. A cold request has no earlier keys to index or compare.
        elif self._pending is None: reason = "content without a canonical form"
        elif self.changed: reason = "a fact of the program changed"
        elif not self.previous or (before := self.known.get(name)) is None:
            reason = "new, or not kept by the last request"
        elif before[1] != signature: reason = "its signature changed"
        elif before[2] != self._pending[0][2]: reason = "its content changed"
        else: reason = "a fact that it read changed: none"
        self.reason = reason
        self.emitted_functions.append((str(function.token.file), name))
        return None

    def _stage(self, key, body, dependencies, types, selections):
        if FORGET:
            dependencies = tuple(pair for pair in dependencies if "dependencies" not in FORGET
                                 and (pair[0][0] if type(pair[0]) is tuple else "functions") not in FORGET)
            if "types" in FORGET: types = ()
            if "selections" in FORGET: selections = ()
        kept = self._dependencies(key, dependencies)
        recorded = type(body)(body.text, body.helpers, body.uses_process, body.uses_network, _MarkerFacts())
        super()._stage(key, recorded, kept, types, selections)
        return recorded  # cache only the markers this request actually asks about

    def capture(self, body):
        pending = self._pending
        recorded = super().capture(body)
        reason, self.reason = self.reason, None
        if pending is not None and recorded is None:
            # Emitted in every request: the text is not kept.
            reason = "read the whole of a table" if self._functions.whole else "read a function without a canonical form"
        if reason: REASONS[reason] += 1
        return recorded


class NotChecked(Exception):
    """The whole check finds a fault in files that the store took: there is no clean build to compare with."""


def keep(store):
    """Make a store that keeps its lowered modules keep their C text as well, from its next emit() on."""
    if store.keep_lowered is None: program_join.keep(store)
    store.keep_lowered.c = KeptC()
    return store


def _generation_timer(profiler):
    """Split a profiled replay without changing the existing C generation scope."""
    from time import perf_counter_ns
    prior = perf_counter_ns()

    def record(part):
        nonlocal prior
        now = perf_counter_ns()
        profiler.add_counter("C generation ns: " + part, now - prior)
        prior = now
    return record


class Emission:
    """One C request for a joined program, with emitter setup chosen by the caller."""

    def __init__(self, store, ir):
        self.store, self.ir = store, ir
        # Each check starts a new sources dictionary, even if it fails before emission.
        self.sources = store.sources
        self.held = getattr(store.keep_lowered, "c", None)
        if self.held is None: self.held = KeptC()  # a clean emission of the joined program
        self.transaction = _EmissionTransaction()
        self.transaction.contents = _Contents(self.held.facts, self.held, ir.functions)

    def _references(self, named, scan):
        transaction, held = self.transaction, self.held
        recorder = transaction.fragments
        recorder.restore()
        # A caller's key can survive a dependency change that rewrites
        # its C text. Only a fragment hit proves the text stayed equal.
        # One function or type more or less changes the table, but only the
        # texts that hold a changed name need another scan.
        if recorder.environment is not None and (changes := _name_changes(held.named, named)) is not None:
            changed = any(changes)
            known = ({text: names for text, names in held.support.items() if _names_hold(text, names, changes)}
                     if changed else held.support.copy())
            # An empty set is a complete answer. Probe once per hit and
            # validate before inserting, without rebuilding the whole index.
            lookup = held.names.get
            for key, text in recorder.reused.items():
                names = lookup(key)
                if names is None: continue
                if not changed or _names_hold(text, names, changes): known[text] = names
            transaction.previous_references = named, known
        return _EmissionTransaction.references(transaction, named, scan)

    def generate(self, backend, *, verified=False, profiler=None):
        store, ir, held, transaction = self.store, self.ir, self.held, self.transaction
        contents = transaction.contents
        digests = contents.digests
        recorder = transaction.fragments = _Recorder(backend, held, contents)
        transaction.references = self._references
        try:
            if profiler is None:
                source, manifest = backend.generate()
            else:
                from time import perf_counter_ns
                recorder.clock = perf_counter_ns
                with profiler.scope("C generation"):
                    transaction.generation_timer = _generation_timer(profiler)
                    try: source, manifest = backend.generate()
                    finally: del transaction.generation_timer
                profiler.add_counter("linkage graph reused", int(contents.calls is not None and contents.calls is contents.prior_calls))
                profiler.add_counter("fragment validation ns", recorder.validation_ns)
                profiler.add_counter("fragment decompression ns", recorder.decompression_ns)
                profiler.add_counter("compressed hits", recorder.compressed_hits)
                profiler.add_counter("zstd hits", recorder.zstd_hits)
                profiler.add_counter("packed hit bytes", recorder.packed_bytes)
                profiler.add_counter("signature declarations reused", recorder.signature_hits)
                profiler.add_counter("layout types reused", recorder.layout_hits)
                profiler.add_counter("fragment hits", recorder.hits)
                profiler.add_counter("bodies emitted", recorder.emitted)
            result = CEmission(source, manifest, backend.native_header, dict(backend.native_modules), backend.native_entry,
                               recorder.hits, recorder.emitted)
            if verified: verify(store, result, backend.profile, ir, digests)
            if store.sources is self.sources and getattr(store.keep_lowered, "c", None) is held:
                if profiler is None:
                    self._publish(recorder)
                else:
                    with profiler.scope("fragment publication"):
                        self._publish(recorder)
                    profiler.add_counter("fragments published", len(recorder.staged))
                    calls = store.keep_lowered.c.calls
                    profiler.add_counter("linkage graph bytes", calls[3] + getsizeof(calls[2]) if calls else 0)
                    profiler.add_counter("linkage graph over budget", int("_call_graph" in vars(backend) and calls is None))
            return result
        finally:
            # Release the references the recorder, emitter and callback have to one another.
            recorder.restore()
            del transaction.references
            transaction.fragments = recorder.backend = None
            vars(backend).pop("declare_shared_for", None)

    def _publish(self, recorder):
        transaction, ir = self.transaction, self.ir
        contents = transaction.contents
        digests = contents.digests
        kept = KeptC()
        kept.named, found = transaction.staged_references
        remaining = PLAIN_BYTES
        for key, fragment in recorder.staged.items():
            body = fragment.body
            # Read the plain text before packing. Only a previously
            # packed hit needs the request's decompressed copy.
            kind = type(body.text)
            text = recorder.reused[key] if kind is bytes else body.text
            # As before, newly emitted text stays plain until first reuse.
            # Keep a bounded share plain thereafter. Packed bodies stay packed.
            if kind is str and PACK and key in recorder.reused:
                size = getsizeof(body.text)
                if size <= remaining:
                    remaining -= size
                else:
                    body = type(body)(packed(body.text), body.helpers, body.uses_process, body.uses_network, body.markers)
                    fragment = type(fragment)(body, fragment.dependencies, fragment.types, fragment.selections)
            kept.fragments[key] = fragment
            names = found.get(text)
            if names is not None: kept.names[key] = names
        # Give the runtime first choice. Skip an oversized text without
        # displacing smaller definitions, and retain only this request.
        remaining = SUPPORT_BYTES
        for text in recorder.support:
            names = found.get(text)
            if names is None or text in kept.support: continue
            size = getsizeof(text) + getsizeof(names)
            if size <= remaining:
                remaining -= size
                kept.support[text] = names
        kept.environment, kept.facts = recorder.environment, contents.staged
        kept.signature_types = recorder.signature_types
        kept.layouts = recorder.keep_layouts()
        kept.records = recorder.records
        if contents.calls is not None:
            rows, graph, _, size = contents.calls
            cycles = vars(recorder.backend).get("mutual_recursion")
            if size + getsizeof(cycles) <= CALL_GRAPH_BYTES:
                kept.calls = rows, graph, cycles, size
        # Only functions of this program stay after an edit.
        kept.digests = {id(function): entry for function in ir.functions.values() if (entry := digests.get(id(function))) is not None}
        kept.emitted = tuple(recorder.emitted_functions)
        self.store.keep_lowered.c = kept


def _prepare(store, ir, profile, profiler=None):
    emission = Emission(store, ir)
    backend = object.__new__(CBackend)
    contents = emission.transaction.contents
    if profiler is not None:
        contents.setup_profile = profiler
        for direction in ("prior", "current"):
            profiler.add_counter(direction + " declarations", 0)
            profiler.add_counter(direction + " declaration ns", 0)
    backend._initialize(ir, profile=profile, _function_emission_reuse=emission.transaction)
    contents.setup_profile = None
    return emission, backend


def emit(store, profile="hosted", verified=False):
    """The C bundle of the checked store, or None if its modules cannot be joined.

    Only a profiled request opens scopes. Verification and recorder bookkeeping
    stay outside backend generation and fragment publication.
    """
    profiler = active()
    if profiler is None:
        ir = program_join.lowered_program(store)
        if ir is None: return None
        emission, backend = _prepare(store, ir, profile)
    else:
        with profiler.scope("IR join"):
            ir = program_join.lowered_program(store)
        if ir is None: return None
        with profiler.scope("emitter setup"):
            emission, backend = _prepare(store, ir, profile, profiler)
    return emission.generate(backend, verified=verified, profiler=profiler)


def _parts(result):
    yield "C text", result.source
    yield "manifest", result.manifest
    yield "header of the units", result.native_header
    yield "entry unit", result.native_entry
    yield "names of the units", list(result.native_modules)
    for name, text in result.native_modules.items(): yield f"unit {name}", text


def difference(ours, theirs):
    """The first part in which two bundles differ, with the place; None when they are equal."""
    for (part, left), (_, right) in zip(_parts(ours), _parts(theirs)):
        if left == right: continue
        if type(left) is not str: return part, f"{str(left)[:80]} / {str(right)[:80]}"
        at = next((at for at, (one, other) in enumerate(zip(left, right)) if one != other), min(len(left), len(right)))
        line = left.count("\n", 0, at) + 1
        return part, f"line {line}: {left[left.rfind(chr(10), 0, at) + 1:at + 60]!r} / {right[right.rfind(chr(10), 0, at) + 1:at + 60]!r}"
    if len(ours.native_modules) != len(theirs.native_modules): return "names of the units", "another number of units"
    return None


def clean(store, profile="hosted"):
    """The bundle of a clean build of the files of store."""
    from crank_lang.frontend.modules import ModuleLoader
    loader = ModuleLoader()
    loader.library_name = store.library_name
    checker, diagnostics = loader.check(loader.discover(store.entry))
    if diagnostics: raise NotChecked(diagnostics[0].code)
    if store.keep_lowered is not None:
        checker.include_tests = store.keep_lowered.include_tests
    backend = CBackend(checker, profile=profile)
    source, manifest = backend.generate()
    return CEmission(source, manifest, backend.native_header, dict(backend.native_modules), backend.native_entry, 0, 0)


def verify(store, result, profile="hosted", ir=None, digests=None):
    """result, after every kept part agreed with one that was made again. For tests and a mode that checks every answer.

    A difference is a compiler error that names the module and the part. Three checks, each of which costs a walk
    or an emission of the whole program: the kept content of each function is its content now; the joined program
    emitted without kept text gives this bundle; and so does a clean build of the files."""
    if ir is None: ir = program_join.join(store)
    if digests is None: digests = getattr(store.keep_lowered, "c", KeptC()).digests
    verified = {}
    for name, function in ir.functions.items():
        known = digests.get(id(function))
        if known is None or known[0] is not function or len(known) != 3: continue
        walk = _kept_content(function)
        if known[2] is _UNKNOWN: verified[id(function)] = function, known[1], walk
        elif known[2] != walk:
            raise RuntimeError(f"compiler error: the kept content of {name} in {function.token.file} is not its content: a kept function was written into")
    backend = CBackend(ir, profile=profile)
    source, manifest = backend.generate()
    again = CEmission(source, manifest, backend.native_header, dict(backend.native_modules), backend.native_entry, 0, 0)
    for other, how in ((again, "emitted without kept text"), (clean(store, profile), "of a clean build")):
        found = difference(result, other)
        if found is None: continue
        part, detail = found
        if part.startswith("unit "): where = f"module {part[5:]}"
        else: where = _function_at(result, other, ir, backend) or "the program"
        raise RuntimeError(f"compiler error: the C text with kept parts is not that {how}: {where}: {part}: {detail}")
    # Record the baseline for detecting writes only after both comparisons pass.
    digests.update(verified)
    return result


def _function_at(ours, theirs, ir, backend):
    """The module and function whose unit differs first, for the message."""
    for name in ours.native_modules:
        if ours.native_modules.get(name) != theirs.native_modules.get(name): return f"module {name}"
    return None
