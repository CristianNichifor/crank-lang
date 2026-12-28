"""Opt-in experiment: emit one program's C function bodies in up to four processes.

``ParallelCBackend`` is a ``CBackend`` whose ``generate()`` forks workers when
the bodies begin. The parent emits the first functions and each worker one
later run of them, from the same verified IR and the same whole-program facts.
The parent then replays the workers' bodies in program order through the
emitter's own body-reuse hook, and everything after the bodies runs once, in
the parent.

The C, the header, the native units and the order of types and helpers are
those of ``CBackend``. A worker only ever saves work: a body it did not
deliver, because it failed, was killed or met a ``Fault``, is emitted by the
parent, which then reports the ordinary diagnostic. The same holds for a worker
that is stopped: it is killed after a while.

Only the hidden ``crank build --compiler-jobs N`` selects this module.
``tools/bench/parallel_emit.py`` measures it.
"""
from dataclasses import dataclass, field
import gc
import io
import os
import pickle
import select
import signal
import struct
import time

from crank_lang.backends.c.backend import CBackend
from crank_lang.support.parallel_budget import Patience, budget, fork_refusal, mark_worker

MAX_WORKERS = 4         # emitting processes, the parent included
MIN_NODES = 3000        # IR nodes; programs of 3,200 still gained, smaller ones were not measured
PAYLOAD_LIMIT = 1 << 28  # bytes; a larger result is emitted again by the parent
LENGTH = struct.Struct("<Q")  # before an answer, so that a cut one is never read
# What a body turns on for the whole bundle. A body never turns one off.
SELECTIONS = ("uses_files", "uses_dirs", "uses_file_time", "uses_random", "uses_process", "uses_network",
              "reads_at", "_native_vectors_emitted")


@dataclass(slots=True)
class WorkerReport:
    """One worker. Clocks are time.perf_counter() of the machine, comparable between processes."""
    functions: int = 0                # assigned to it
    replayed: int = 0                 # taken from it
    payload_bytes: int = 0
    times: dict = field(default_factory=dict)   # its own clocks, when it answered
    asked: float = 0.0                # the parent began to wait for the answer
    received: float = 0.0             # the parent held the bodies
    status: int | None = None         # wait status
    usage: object = None              # resource usage


@dataclass(slots=True)
class ParallelReport:
    """What one generate() did."""
    serial_reason: str | None = None  # why no worker ran, or None
    functions: int = 0
    replayed: int = 0                 # taken from a worker
    recovered: int = 0                # assigned to a worker, emitted by the parent
    marks: dict = field(default_factory=dict)   # the parent's time.perf_counter() at each step
    workers: list = field(default_factory=list)

    @property
    def worker_functions(self): return sum(worker.functions for worker in self.workers)


@dataclass(frozen=True, slots=True)
class _Body:
    """The attributes generate() reads of a reused body."""
    text: str
    helpers: frozenset = frozenset()
    uses_process: bool = False
    uses_network: bool = False


class _RequestedSpellings(dict):
    """The emitter's memo of C type names, noting each type first requested here.

    Requesting a type is what declares it, so the same requests in the same
    order declare the same types in the same order.
    """
    __slots__ = ("known", "requested")

    def __init__(self, spellings):
        super().__init__(spellings)
        self.known = set(spellings)
        self.requested = []

    def get(self, ty, default=None):
        if ty not in self.known:
            self.known.add(ty)
            self.requested.append(ty)
        return super().get(ty, default)


def serial_reason(emitter):
    """Why this emitter must run in one process, or None.

    The refused modes read or write emitter state that a worker does not send
    back: audits, line maps, no-trap diagnostics and file task groups."""
    refusal = fork_refusal()
    if refusal is not None: return refusal
    if emitter.audit_ir: return "audit"
    if emitter._function_emission_reuse is not None: return "session"
    if emitter.no_trap: return "no-trap"
    if emitter.debug_lines: return "debug lines"
    if emitter.native_lines is not None: return "coverage"
    if emitter.task_file_pair_experiment or emitter.task_file_cancel_experiment or emitter.file_read_deadlines:
        return "file tasks"
    return None


def split(weights, shares):
    """Where to cut the functions into runs that carry the given shares of the weight.

    The answer has a cut before every run but the first, in ascending order. Two
    equal cuts enclose an empty run."""
    whole, cuts, goal, reached, index = sum(weights), [], 0, 0, 0
    for share in shares[:-1]:
        goal += whole * share
        # Cut on the side of the boundary function that lies closer.
        while index < len(weights) and reached + weights[index] / 2 < goal:
            reached += weights[index]
            index += 1
        cuts.append(index)
    return cuts


class _Worker:
    """The emission hook inside the forked process; it never returns to a caller."""
    def __init__(self, emitter, first, last, descriptor, started):
        self.emitter, self.first, self.last = emitter, first, last
        self.descriptor, self.started = descriptor, started
        self.emitting = False
        self.bodies = {}
        self.spellings = emitter.ctype_spellings = _RequestedSpellings(emitter.ctype_spellings)
        # The parent applies this step to every body, replayed ones included.
        emitter.atomic_body = lambda fn, signature: None

    def lookup(self, fn, signature, *, disabled=False):
        if not self.emitting and fn.value != self.first: return _Body("")
        self.emitting = True
        for name in SELECTIONS: self.emitter.__dict__.pop(name, None)
        self.spellings.requested = []
        return None

    def capture(self, fn, signature, body, helpers, *, disabled=False, uses_process=False, uses_network=False):
        selected = tuple(name for name in SELECTIONS if getattr(self.emitter, name, False))
        self.bodies[fn.value] = (body, frozenset(helpers), uses_process, uses_network,
                                 tuple(self.spellings.requested), selected)
        if fn.value == self.last: self.leave()

    def leave(self):
        """Deliver the finished bodies and end the process without any handler of the parent."""
        status = 1
        try:
            times = {"started": self.started, "emitted": time.perf_counter()}
            probe = self.emitter.worker_probe
            if probe is not None: times["probe"] = probe()
            before = time.perf_counter()
            bodies = pickle.dumps(self.bodies, protocol=pickle.HIGHEST_PROTOCOL)
            times["dump"] = time.perf_counter() - before
            if len(bodies) <= PAYLOAD_LIMIT:
                answer = pickle.dumps(times) + bodies
                with open(self.descriptor, "wb") as stream:
                    stream.write(LENGTH.pack(len(answer)))
                    stream.write(answer)
                status = 0
        finally:
            os._exit(status)


@dataclass(slots=True)
class _Run:
    """The parent's side of one worker."""
    pid: int | None
    descriptor: int | None
    report: WorkerReport
    patience: Patience
    bodies: dict | None = None


class _Parent:
    """The emission hook of the calling process."""
    def __init__(self, emitter, report, processes):
        self.emitter, self.report, self.processes = emitter, report, processes
        self.runs, self.assigned = [], {}  # function name -> its run

    def mark(self, name): self.report.marks[name] = time.perf_counter()

    def references(self, named, scan, *, runtime=None):
        """One emission has no last request whose answers could serve."""
        return scan

    def set_environment(self, environment):
        emitter, report = self.emitter, self.report
        functions = list(emitter.ir.functions)
        weights = [emitter.linkage_facts(fn)[1] for fn in emitter.ir.functions.values()]
        report.functions = len(functions)
        if sum(weights) < emitter.min_nodes:
            report.serial_reason = "small"
            return
        first = emitter.parent_share
        if first is None: first = 1 / self.processes
        cuts = split(weights, [first] + [(1 - first) / (self.processes - 1)] * (self.processes - 1))
        runs = [functions[start:end] for start, end in zip(cuts, cuts[1:] + [len(functions)]) if start < end]
        if not cuts[0] or not runs:
            report.serial_reason = "one function"
            return
        self.mark("fork")
        for names in runs:
            if self.start(names): return  # the worker: generate() ends in its leave()
            if report.serial_reason is not None: break
        self.mark("forked")
        # A later fork that failed leaves its functions to the parent.
        if self.runs: report.serial_reason = None

    def start(self, names):
        """Fork the worker for these functions; true in the worker."""
        emitter, report = self.emitter, self.report
        try:
            descriptor, sink = os.pipe()
        except OSError:
            report.serial_reason = "pipe failed"
            return False
        try:
            pid = os.fork()
        except OSError:
            os.close(descriptor)
            os.close(sink)
            report.serial_reason = "fork failed"
            return False
        if pid == 0:
            started = time.perf_counter()
            mark_worker()
            # Hold no pipe of another worker: its reader is the parent alone.
            for other in (descriptor, *(run.descriptor for run in self.runs)): os.close(other)
            gc.disable()
            emitter._function_emission_reuse = _Worker(emitter, names[0], names[-1], sink, started)
            return True
        os.close(sink)
        run = _Run(pid, descriptor, WorkerReport(functions=len(names)), Patience(pid))
        self.runs.append(run)
        report.workers.append(run.report)
        for name in names: self.assigned[name] = run
        return False

    def lookup(self, fn, signature, *, disabled=False):
        run = self.assigned.get(fn.value)
        if run is None: return None
        if run.bodies is None:
            run.report.asked = time.perf_counter()
            run.bodies = self.receive(run)
            run.report.received = time.perf_counter()
        found = run.bodies.pop(fn.value, None)
        if found is None:
            self.report.recovered += 1
            return None
        text, helpers, uses_process, uses_network, types, selected = found
        for ty in types: self.emitter.ctype(ty)
        for name in selected: setattr(self.emitter, name, True)
        run.report.replayed += 1
        self.report.replayed += 1
        return _Body(text, helpers, uses_process, uses_network)

    def capture(self, fn, signature, body, helpers, *, disabled=False, uses_process=False, uses_network=False):
        pass

    def receive(self, run):
        """The worker's bodies by function name; empty when it did not deliver them whole.

        The length tells a whole answer, so the parent need not wait for the
        worker to give its memory back; close() ends and reaps it."""
        poll, answer = select.poll(), bytearray()
        poll.register(run.descriptor, select.POLLIN)
        while True:
            left = run.patience.left()
            if poll.poll(left * 1000):
                data = os.read(run.descriptor, 1 << 20)
                if not data: break
                answer += data
                run.patience.answered()
            elif not left: break  # stopped, not slow
        os.close(run.descriptor)
        run.descriptor = None
        if len(answer) < LENGTH.size or LENGTH.unpack_from(answer)[0] != len(answer) - LENGTH.size: return {}
        run.report.payload_bytes = len(answer)
        stream = io.BytesIO(answer)
        stream.seek(LENGTH.size)
        run.report.times = pickle.load(stream)
        return pickle.load(stream)

    def close(self):
        """Leave no process or descriptor behind, whatever ended the emission."""
        for run in self.runs:
            if run.descriptor is not None:
                # Its answer was never asked for: the emission ended early.
                os.close(run.descriptor)
                run.descriptor = None
            # A worker that has answered has nothing left to do, and one that is stopped would never end.
            try: os.kill(run.pid, signal.SIGKILL)
            except ProcessLookupError: pass
        for run in self.runs:
            if run.pid is None: continue
            pid, run.pid = run.pid, None
            try: _, run.report.status, run.report.usage = os.wait4(pid, 0)
            except ChildProcessError: pass  # reaped elsewhere


class ParallelCBackend(CBackend):
    """CBackend with the same results, emitting eligible programs in several processes."""
    workers = None       # emitting processes, the parent included; None takes what the budget allows
    min_nodes = MIN_NODES
    parent_share = None  # of the IR nodes, emitted by the parent; None gives every process as much
    worker_probe = None  # measurement and fault injection: called in the worker before it answers
    parallel_report = None

    def generate(self):
        report = self.parallel_report = ParallelReport()
        processes = self.workers
        if processes is None: processes = budget(MAX_WORKERS)
        elif type(processes) is not int or not 1 <= processes <= MAX_WORKERS:
            raise ValueError(f"workers must be 1 to {MAX_WORKERS}")
        report.serial_reason = "one worker" if processes == 1 else serial_reason(self)
        if report.serial_reason is not None: return super().generate()
        parent = self._function_emission_reuse = _Parent(self, report, processes)
        process = os.getpid()
        try:
            parent.mark("start")
            result = super().generate()
            parent.mark("end")
            return result
        finally:
            hook = self._function_emission_reuse
            if type(hook) is _Worker: hook.leave()  # a Fault or an interrupt: deliver what is complete
            if os.getpid() != process: os._exit(1)  # a worker that failed before it had its hook
            self._function_emission_reuse = None
            parent.close()
