"""An order for checking the modules of one program, from the dependencies that the compiler itself reads.

docs/design/module-interfaces-design.md, slice D: a module is checked against the interfaces of the
modules below it, so it can start when those are done. A frontier holds the modules whose dependencies
all lie in earlier frontiers. Modules of one frontier do not read each other.

ScheduledStore checks the modules one after another in this order. ParallelStore checks them in worker
processes, a module as soon as those below it are done. Both give the same answers, and the ordinary
ModuleStore stays the default: nothing in the compiler uses these. tools/bench/benchmark_module_schedule.py
measures them. A ParallelStore raises when a worker is lost; check_parallel then checks again without workers.

An import statement does not name every dependency. The prelude (Equal, Host, stdio) and the modules with
the error enums of builtins are found while names are resolved. compiler_graph asks the module loader for all
of them; import_graph has the import statements only, but can also show a cycle.
"""
from dataclasses import dataclass
import gc
from multiprocessing import connection, get_context
import os
from pathlib import Path
import signal
import socket
import struct
import tempfile
from time import monotonic, perf_counter, process_time
import traceback

from crank_lang.frontend.frontend import Fault, clone_ast, _TASK_FORMS_PARSED
from crank_lang.frontend.modules import COMPILER_MODULES, ModuleLoader, _parse_module, parse_import
from crank_lang.incremental.module_cache import CachedStore, Miss, StoredModule
from crank_lang.incremental.module_store import ModuleStore, WholeProgram
from crank_lang.ir.parallel_verify import _host_unmet, _usable_cpus
from crank_lang.ir.stable_names import module_names
from crank_lang.semantics.arena_provenance import scc_order
from crank_lang.support.parallel_budget import mark_worker


@dataclass(frozen=True)
class ModuleGraph:
    entry: Path
    names: dict         # file -> its name in stable_names.module_names, "" for the entry
    dependencies: dict  # file -> the files that it reads itself
    implicit: frozenset = frozenset()  # (importer, file) of dependencies without an import statement


@dataclass(frozen=True)
class Unit:
    """What is checked in one step: a module, or all modules of an import cycle."""
    modules: tuple  # files, by name
    depends: tuple  # numbers of the units that must be done before
    frontier: int
    cyclic: bool    # the checker refuses it (E201)


@dataclass(frozen=True)
class Schedule:
    units: tuple      # in the order of a serial check; the number of a unit is its place here
    frontiers: tuple  # numbers of units

    @property
    def cycles(self):
        return tuple(unit.modules for unit in self.units if unit.cyclic)


def schedule(graph):
    """The frontiers of a graph. Within a frontier units stand by module name.

    The names hold no directory of the machine, and neither the order of imports nor that of discovery
    counts. So an edit moves a module only if it changes its depth or its name."""
    files = sorted(graph.dependencies, key=lambda file: (graph.names[file], str(file)))
    # Dependencies first, so the frontier of each is known when an importer asks.
    place = {file: at for at, file in enumerate(files)}
    components = [sorted(members, key=place.__getitem__) for members in scc_order(files, graph.dependencies)]
    owner = {file: number for number, members in enumerate(components) for file in members}
    below, depth, frontiers = [], [], []
    for number, members in enumerate(components):
        below.append({owner[target] for file in members for target in graph.dependencies[file]} - {number})
        depth.append(1 + max((depth[held] for held in below[number]), default=-1))
        if depth[number] == len(frontiers): frontiers.append([])
        frontiers[depth[number]].append(number)
    order = [number for frontier in frontiers for number in sorted(frontier, key=lambda held: place[components[held][0]])]
    numbers = {number: at for at, number in enumerate(order)}
    units = tuple(Unit(tuple(components[number]), tuple(sorted(numbers[held] for held in below[number])), depth[number],
                       len(components[number]) > 1 or components[number][0] in graph.dependencies[components[number][0]])
                  for number in order)
    return Schedule(units, tuple(tuple(sorted(numbers[held] for held in frontier)) for frontier in frontiers))


def _graph(entry, edges, imports, implicit=frozenset()):
    return ModuleGraph(entry, dict(zip(edges, module_names(tuple(edges), entry, imports), strict=True)),
                       {file: tuple(targets) for file, targets in edges.items()}, implicit)


class _GraphLoader(ModuleLoader):
    """Records which module asked for which, whatever the reason."""

    collect_identities = False

    def __init__(self, sources, trees):
        super().__init__(parse_cache=self)
        self.known, self.trees, self.edges = sources, trees, {}

    def parse(self, path, source):
        # The loader writes into a tree, and the check of the module still needs its own.
        return clone_ast(self.trees[path]) if path in self.trees else _parse_module(path, source)

    def read_source(self, path):
        return self.known[path] if path in self.known else super().read_source(path)

    def visit(self, path, entry=False, import_token=None):
        path = self.real(path)
        self.edges.setdefault(path, {})
        # The enum of a builtin can stand in the module that calls it.
        if self.active and self.active[-1] != path: self.edges[self.active[-1]][path] = None
        return super().visit(path, entry=entry, import_token=import_token)


def compiler_graph(entry, sources=(), trees=()):
    """Every dependency that a check of entry reads. Raises the Fault of the loader, E201 for a cycle.

    sources: file -> text already read, so that the graph is about the same text as the check.
    trees: file -> what _parse_module made of that text, for files that need no second parse."""
    entry, before = Path(entry).resolve(), _TASK_FORMS_PARSED[0]
    loader = _GraphLoader(dict(sources), dict(trees))
    try: loader.visit(entry, entry=True)
    finally: _TASK_FORMS_PARSED[0] = before  # parsing sets this for the whole process
    written = {(importer, target) for importer, _, target, _ in loader.imports}
    implicit = frozenset((file, target) for file, targets in loader.edges.items() for target in targets) - written
    return _graph(entry, loader.edges, loader.imports, implicit)


def import_graph(entry):
    """The import statements below entry, cycles included. Not enough to start checks from: see compiler_graph."""
    entry, before = Path(entry).resolve(), _TASK_FORMS_PARSED[0]
    loader = ModuleLoader()
    loader._entry = entry
    edges, imports, pending = {}, [], [entry]
    try:
        while pending:
            path = pending.pop()
            if path in edges: continue
            edges[path] = {}
            for node in _parse_module(path, loader.read_source(path)).children:
                if node.kind != "import": continue
                name = parse_import(node, loader.named_collections)[0]
                if name in COMPILER_MODULES: continue
                target = loader.resolve_import(path, name, node.token).resolve()
                if not target.is_file(): raise Fault("E202", f"Module file not found: {target}", node.token)
                edges[path][target] = None
                imports.append((path, name, target, node.token))
                pending.append(target)
    finally: _TASK_FORMS_PARSED[0] = before
    return _graph(entry, edges, imports)


class ScheduledStore(ModuleStore):
    """A ModuleStore that checks frontier after frontier, still one module at a time.

    A fault, a cycle or a construct that needs the whole program goes to the ordinary check, as in ModuleStore."""

    schedule = graph = None

    def _start(self):
        super()._start()
        self.schedule = None
        self.unscheduled = []  # (importer, file) checked inside the check of an importer: a hole in the graph

    def module(self, path):
        if self.schedule is None: self._check_frontiers()
        # A module that is being checked is not in modules. One that is only compared with its last check can
        # still name a file that the program no longer reads.
        if self.active and self.active[-1] not in self.modules and path not in self.done and path not in self.active:
            self.unscheduled.append((self.active[-1], path))
        return super().module(path)

    def _check_frontiers(self):
        # The loader stops at the first cycle, and the imports that _start read show each of them.
        imported = _graph(self.entry, {file: dict.fromkeys(targets.values()) for file, (_, targets) in self.targets.items()}, self.imports)
        if schedule(imported).cycles: raise WholeProgram("import cycle")
        self.graph = compiler_graph(self.entry, self.sources, self.parsed)
        self.schedule = schedule(self.graph)
        self._check_units()

    def _check_units(self):
        for unit in self.schedule.units:
            for path in unit.modules: self._check_scheduled(path)

    def _check_scheduled(self, path):
        self.module(path)


class WorkerFailed(RuntimeError):
    """A worker process ended, gave no answer in time, or met an exception that is no answer about the program."""


@dataclass(frozen=True)
class Step:
    """One module checked by a worker. Times are of perf_counter, which all processes of a machine share."""
    path: Path
    unit: int
    worker: int
    began: float
    checked: float  # the check is done; what follows writes the module for the other processes
    ended: float
    cpu: float      # processor seconds from began to checked
    write_cpu: float
    size: int       # bytes written


_CARRIED = ("source", "spellings", "targets", "reach", "direct", "warnings", "warned", "tasks", "makes_arenas", "asks_arenas", "meant")


class ParallelStore(ScheduledStore):
    """A ScheduledStore that checks modules in worker processes.

    The workers are forks made after the sources are parsed and every module has its number, so all of
    them start from the same state. A checked module travels as the file that CachedStore would write for it,
    and a worker reads of it what it needs. This process alone chooses what runs and merges the results.

    The answer does not depend on which worker is faster. If checks fail, the one that stands first in the
    schedule counts, as in a serial check: units before it are finished first, and results of units after
    it are dropped.

    It checks without workers when they cannot help or a fork is not safe; serial_reason says why. close()
    removes the folder of the checked modules, and the store cannot check after that."""

    serial_reason = None  # why the last check started no worker, or None

    def __init__(self, entry, workers):
        if workers < 1: raise ValueError("workers must be positive")
        super().__init__(entry)
        self.workers = workers
        # A folder that cannot be removed is no fault of the program.
        self._folder = tempfile.TemporaryDirectory(prefix="crank-modules-", ignore_cleanup_errors=True)
        self.folder, self.constants = Path(self._folder.name), {}
        self.steps, self.ended = [], []  # of the last check: every Step, and what on_exit returned in each worker

    read, _write, _put = CachedStore.read, CachedStore._write, CachedStore._put
    on_exit = None  # called in a worker when it has nothing left to do; for measurements

    def close(self): self._folder.cleanup()

    def __enter__(self): return self

    def __exit__(self, *raised): self.close()

    def _patience(self):
        """Seconds that a worker may take for one step before it counts as stuck.

        Too short only costs time, because the program is then checked again without workers, but it would cost it on
        each run. So the limit is far above any real step. It grows with the sources of the whole program:
        a module also compiles the generic functions that it uses from others, and one of 90 bytes took longer
        than one of 8,000. Checking all modules took about 7 microseconds per byte on a busy machine, and this
        allows 100 for a single one, on top of a minute for a machine that swaps or is overloaded."""
        return 60 + sum(map(len, self.sources.values())) / 10_000

    def _alone(self):
        """Why this check runs without workers, or None."""
        if len(self.schedule.units) < 2: return "fewer than two units"
        if reason := _host_unmet(): return reason
        # One worker was asked for to measure what the workers cost, so that is not refused.
        return "needs two CPUs" if self.workers > 1 and _usable_cpus() < 2 else None

    def _check_frontiers(self):
        self.steps, self.ended, self.serial_reason = [], [], None
        super()._check_frontiers()

    def _check_units(self):
        self.serial_reason = self._alone()
        if self.serial_reason: return super()._check_units()
        # Numbers stand in the names of declarations. The serial check gives them in this order too.
        for unit in self.schedule.units:
            for path in unit.modules:
                if path not in self.texts: self._read_unnamed(path)
                self.number(path)
        self.names()
        _Pool(self).run()

    def _record(self, path):
        """What a process needs to have the module without checking it."""
        module = self.modules[path]
        return path, module.identity, {name: getattr(module, name) for name in _CARRIED}

    def _receive(self, record):
        path, identity, carried = record
        module = StoredModule(self, path, identity)
        for name, value in carried.items(): setattr(module, name, value)
        module.used = {below: self.modules[below] for below in module.reach}
        self.modules[path] = module
        self.done.add(path)

    def _prune(self):
        """Files that no module here was checked against have no reader left."""
        self.parsed.clear()
        live = {getattr(held, "identity", None) for module in self.modules.values() for held in (module, *module.used.values())}
        for file in self.folder.glob("*.json"):
            if file.stem not in live: file.unlink()

    def _work(self, channel):
        """The life of a worker: check what is asked for until the channel closes or brings None."""
        # What the fork inherited never becomes garbage here, and a collection would copy its pages.
        gc.freeze()
        while (task := channel.recv()) is not None:
            path, news = task
            for record in news:
                if record[1] is None: self.done.add(record[0])  # it still holds, and the fork has it
                elif record[0] not in self.done: self._receive(record)
            began, cpu = perf_counter(), process_time()
            checked = spent = size = 0
            try:
                self.modules.pop(path, None)  # this process has found that it must be checked again
                self.module(path)
                checked, spent = perf_counter(), process_time()
                module = self.modules[path]
                module.identity = self._write(module)
                size = (self.folder / f"{module.identity}.json").stat().st_size
                answer = "checked", self._record(path)
            except Exception as error: answer = _failure(error)
            ended = perf_counter()
            channel.send((*answer, self.unscheduled, (began, checked or ended, ended, (spent or process_time()) - cpu, process_time() - spent if spent else 0.0, size)))
            self.unscheduled = []
        channel.send(self.on_exit() if self.on_exit else None)


def check_parallel(entry, workers):
    """The Checked of ModuleStore(entry).check(), from worker processes if they last.

    A lost worker or a file that cannot be used says nothing about the program. Then everything from
    the workers is dropped and the ordinary store checks from the start. A fault in the program is an answer, not
    an exception, so it is never tried again here."""
    try:
        with ParallelStore(entry, workers) as store: return store.check()
    except (WorkerFailed, OSError, Miss): pass
    return ModuleStore(entry).check()


def _failure(error):
    """(kind, what it says) of an exception that ends the check of a unit, in a form that another process can read."""
    if isinstance(error, WholeProgram): return "whole", str(error)
    if isinstance(error, Fault): return "fault", error.diagnostic
    if isinstance(error, RecursionError): return "whole", "nesting"
    return "broken", "".join(traceback.format_exception(error))


GRACE = 1.0  # seconds that a process gets to end, once it has closed its channel or was killed


class _Pool:
    """Runs the units of one check. Only units that must be checked again reach a worker."""

    def __init__(self, store):
        self.store, self.units = store, store.schedule.units
        self.workers = min(store.workers, len(self.units), max(1, _usable_cpus()))
        self.patience = store._patience()
        count = len(self.units)
        self.importers = [[] for _ in range(count)]
        for at, unit in enumerate(self.units):
            for held in unit.depends: self.importers[held].append(at)
        # The longest chain of sources above a unit. It chooses what runs first, never what the answer is.
        self.chain = [0] * count
        for at in reversed(range(count)):
            size = sum(len(store.sources[path]) for path in self.units[at].modules)
            self.chain[at] = size + max((self.chain[held] for held in self.importers[at]), default=0)
        self.missing = [len(unit.depends) for unit in self.units]
        self.ready = [at for at in range(count) if not self.missing[at]]
        self.failed = None   # (unit, *_failure) of the first failure in the order of the schedule
        self.replaced = {}   # unit -> the module that stood there before this check
        self.checked = set() # units that a worker has checked
        self.channels, self.processes, self.running = [], [], {}
        self.until = {}      # worker -> when it counts as stuck
        self.news = []       # records of modules done, in the order in which they were done
        self.told = []       # how many of them each worker has

    def run(self):
        try:
            self._loop()
            self._finish()
        finally:
            # Nothing that a worker still does counts now, and a stuck one would never see that its channel is closed.
            for process in self.processes: process.kill()
            for channel in self.channels: channel.close()
            for process in self.processes: process.join(GRACE)

    def _loop(self):
        while True:
            self._settle()
            while self.ready and len(self.running) < self.workers: self._send()
            if not self.running: return
            oldest = min(self.running, key=self.until.get)
            answered = connection.wait([self.channels[worker] for worker in self.running], max(0, self.until[oldest] - monotonic()))
            # The others may go on answering, so look at the oldest one each time.
            if self.channels[oldest] not in answered and monotonic() >= self.until[oldest]: self._lost(oldest)
            for channel in answered: self._answer(self.channels.index(channel))

    def _settle(self):
        """Take what is ready and has not changed, and drop what stands after a failure."""
        waiting, self.ready = self.ready, []
        while waiting:
            at = waiting.pop()
            path, = self.units[at].modules  # a cycle never comes here
            store = self.store
            known = store.modules.get(path)
            try: current = known is not None and store._current(known)
            except Exception as error:
                self._fail(at, *_failure(error))
                continue
            if not current:
                self.ready.append(at)
                continue
            store.done.add(path)
            self.news.append((path, None, None))
            waiting += self._release(at)
        if self.failed: self.ready = [at for at in self.ready if at < self.failed[0]]
        self.ready.sort(key=lambda at: (-self.chain[at], at))

    def _fail(self, at, kind, text):
        if self.failed is None or at < self.failed[0]: self.failed = at, kind, text

    def _release(self, at):
        free = []
        for held in self.importers[at]:
            self.missing[held] -= 1
            if not self.missing[held]: free.append(held)
        return free

    def _send(self):
        if not self.channels: self._fork()
        at = self.ready.pop(0)
        worker = min(set(range(len(self.channels))) - self.running.keys())
        self.running[worker], self.until[worker] = at, monotonic() + self.patience
        news, self.told[worker] = self.news[self.told[worker]:], len(self.news)
        try: self.channels[worker].send((self.units[at].modules[0], news))
        except OSError: self._lost(worker)

    def _fork(self):
        context = get_context("fork")
        # Ctrl-C reaches every process of the terminal. This one answers it and ends the workers. It waits until
        # each worker ignores it and stands in self.processes, or one would print a traceback or be left behind.
        mask = signal.pthread_sigmask(signal.SIG_BLOCK, ())
        try:
            signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})
            # The fork has every module that was found unchanged up to now.
            for worker in range(self.workers):
                here, there = context.Pipe()
                self._limit(here)
                process = context.Process(target=self._child, args=(there, [*self.channels, here], mask), daemon=True)
                process.start()
                there.close()
                self.channels.append(here)
                self.processes.append(process)
                self.told.append(0)
        finally: signal.pthread_sigmask(signal.SIG_SETMASK, mask)

    def _limit(self, channel):
        """Let no read or write on this end take longer than a step may: the worker can stop within a message.

        They raise BlockingIOError then. The other end has no limit, because a worker without work waits for long."""
        limit = struct.pack("@ll", int(self.patience), int(self.patience % 1 * 1e6))
        with socket.socket(fileno=os.dup(channel.fileno())) as end:
            for option in (socket.SO_RCVTIMEO, socket.SO_SNDTIMEO): end.setsockopt(socket.SOL_SOCKET, option, limit)

    def _child(self, channel, others, mask):
        mark_worker()
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        # An end that a sibling still holds would keep a closed channel open.
        for other in others: other.close()
        try: self.store._work(channel)
        except (EOFError, OSError): pass  # the check is over

    def _lost(self, worker):
        at, process = self.running.get(worker), self.processes[worker]
        name = "" if at is None else f" while it checked {self.store.graph.names[self.units[at].modules[0]] or 'the entry'}"
        # A process closes its channel shortly before it has a status.
        process.join(GRACE)
        if process.exitcode is None: raise WorkerFailed(f"Worker {worker} gave no answer in time{name}")  # run kills it
        raise WorkerFailed(f"Worker {worker} ended with status {process.exitcode}{name}")

    def _answer(self, worker):
        try: kind, held, unscheduled, times = self.channels[worker].recv()
        except (EOFError, OSError): self._lost(worker)
        at, store = self.running.pop(worker), self.store
        path = self.units[at].modules[0]
        store.steps.append(Step(path, at, worker, *times))
        store.unscheduled += unscheduled
        if kind != "checked":
            self._fail(at, kind, held)
            return
        self.replaced[at] = store.modules.get(path)
        self.checked.add(at)
        store._receive(held)
        self.news.append(held)
        self.ready += self._release(at)

    def _finish(self):
        store, last = self.store, self.failed[0] if self.failed else len(self.units)
        for at in sorted(self.checked):
            path = self.units[at].modules[0]
            if at < last: store.rechecked.append(str(path))
            elif self.replaced[at] is None: del store.modules[path]
            else: store.modules[path] = self.replaced[at]
        if self.failed:
            at, kind, text = self.failed
            # As in a serial check, a module that failed is gone, and one that could not be compared stays.
            if any(step.unit == at for step in store.steps): store.modules.pop(self.units[at].modules[0], None)
            if kind == "fault": raise Fault(text.code, text.message, text.token, text.hint, notes=text.notes)
            raise WholeProgram(text) if kind == "whole" else WorkerFailed(text)
        for worker, channel in enumerate(self.channels):
            try: channel.send(None)
            except OSError: self._lost(worker)
        for worker, channel in enumerate(self.channels):
            try: store.ended.append(channel.recv())
            except (EOFError, OSError): self._lost(worker)
        store._prune()


def makespan(plan, seconds, workers, *, encode=None, decode=None):
    """Seconds until the last unit is done when workers take ready units, the longest remaining chain first.

    seconds, encode and decode hold one value per unit. A worker decodes each interface below
    its unit once, unless it checked that module itself. A model: no worker disturbs another."""
    count = len(plan.units)
    encode, decode = encode or [0.0] * count, decode or [0.0] * count
    importers, chain, reach = [[] for _ in range(count)], [0.0] * count, []
    for at, unit in enumerate(plan.units):
        reach.append(set(unit.depends).union(*(reach[held] for held in unit.depends)))
        for held in unit.depends: importers[held].append(at)
    for at in reversed(range(count)): chain[at] = seconds[at] + max((chain[held] for held in importers[at]), default=0.0)
    free, held_by, done = [0.0] * workers, [set() for _ in range(workers)], {}
    while len(done) < count:
        ready = {at: max((done[held] for held in unit.depends), default=0.0)
                 for at, unit in enumerate(plan.units) if at not in done and all(held in done for held in unit.depends)}
        worker = min(range(workers), key=lambda held: (free[held], held))
        now = max(free[worker], min(ready.values()))
        at = min((held for held, since in ready.items() if since <= now), key=lambda held: (-chain[held], held))
        missing = reach[at] - held_by[worker]
        free[worker] = done[at] = now + sum(decode[held] for held in missing) + seconds[at] + encode[at]
        held_by[worker] |= missing | {at}
    return max(done.values(), default=0.0)
