"""Opt-in experiment: the audit of finished IR split over two to four processes.

Nothing in the compiler calls this. `verify` accepts and rejects what the
serial replays accept and reject, with the same exception. The caller checks
one share of the functions and each forked child another, so no more than
`workers` processes run.

Each replay is the unchanged one from its own module. A replay whose only
program-wide loop is "for each function" gets a view of the program: lookups
see every function and iteration yields one share. The view records what the
replay really iterated. The program is accepted only if all records together
name every function exactly once for every such replay. Replays that carry
facts between functions, slab brands and origins, run whole in the last process.

Order and failure:
- `verify_ir` must accept all functions before any process starts another
  replay, as in the serial pass. The later ones may rely on what it checked.
- No parallel result is ever reported as an error. After a rejection, a lost
  child, a timeout or an incomplete record the serial audit runs from the
  start, so its first error is the error. If one process rejected a program
  that the serial audit accepts, `ParallelDisagreement` is raised.
"""
from copy import copy
from dataclasses import dataclass
import gc
import json
import os
import select
import signal
import sys
import time

from crank_lang.ir import allocator_verify, ir_verify, loop_verify, origin_verify, ownership_verify, pass_verify, place_verify
from crank_lang.ir.shared_bodies import SharedBodies
from crank_lang.support.parallel_budget import fork_refusal, mark_worker

MAXIMUM_WORKERS = 4
# With fewer statements the processes cost about what they save. Measured with
# tools/bench/parallel_verify.py: no gain at 1,300, a small one at 1,800.
MINIMUM_STATEMENTS = 2_000
# Cost of the whole-program replays as a fraction of the per-function ones in
# the second round: without and with the input audit. Only balance depends on it.
WHOLE_SHARES = 1.0, 0.3
# What `pass_verify.structural` names. If it changes, _steps may lack a check.
STRUCTURAL_NAMES = frozenset((
    "verify_ir", "IRInvariantError", "enabled", "functions", "items", "node", "any", "attrs", "nodes",
    "children", "value", "diagnostic", "message", "removeprefix", "failure", "binding_info", "loop_verify",
    "verify_providers", "OriginEvidence", "verify_places", "SharedBodies", "slab_proofs", "values", "ranges",
    "of", "crank_lang.ir.ir_verify", "crank_lang.ir", "crank_lang.ir.allocator_verify",
    "crank_lang.ir.origin_verify", "crank_lang.ir.place_verify", "crank_lang.ir.shared_bodies"))


class ParallelDisagreement(RuntimeError):
    """One process rejected a program that the serial audit accepts."""


class _Unavailable(Exception):
    """The parallel attempt proved nothing. The serial audit decides."""


class _Rejected(Exception):
    """A replay raised in one of the processes."""


@dataclass(frozen=True)
class Outcome:
    mode: str  # "parallel" or "serial"
    reason: str = ""  # why the serial audit ran
    shares: tuple = ()  # function names by round and process, the caller's first and the whole-program one's last
    cpu: tuple = ()  # by process: CPU seconds of the structure replay and of the later ones


class _Share(dict):
    """All functions for lookups, one share of them for iteration."""

    def __init__(self, functions, share):
        super().__init__(functions)
        self.share, self.iterated = share, []

    def _each(self, form):
        seen = []
        for position, (name, fn) in enumerate(dict.items(self)):
            if position in self.share:
                yield form(name, fn)
                seen.append(position)
        # Reached only when the replay asked for the function after the last.
        self.iterated.append(seen)

    def items(self):
        return self._each(lambda name, fn: (name, fn))

    def values(self):
        return self._each(lambda name, fn: fn)

    def __iter__(self):
        return self._each(lambda name, fn: name)


def _ranges(ir, stage, bodies):
    for fn in ir.functions.values():
        loop_verify.ranges(fn, stage, bodies.of(fn))


def _steps(stage, input_stage):
    """(name, loops over the functions, replay) in serial order; no loops means the whole program."""
    steps = [
        ("structure", 1, lambda ir, bodies: ir_verify.verify_ir(ir)),
        ("slab brands", 0, lambda ir, bodies: pass_verify.slab_proofs(ir, bodies)),
        ("providers", 1, lambda ir, bodies: allocator_verify.verify_providers(ir, stage, bodies)),
        ("places", 1, lambda ir, bodies: place_verify.verify_places(ir, stage, bodies)),
        ("origins", 0, lambda ir, bodies: origin_verify.OriginEvidence(ir, stage, verify_drops=True, bodies=bodies)),
        ("ranges", 1, lambda ir, bodies: _ranges(ir, stage, bodies)),
    ]
    if input_stage is not None:
        steps += [
            # Its first loop checks the dyn tables, its second the calls.
            ("calls", 2, lambda ir, bodies: pass_verify.concrete_calls(ir, input_stage)),
            ("tasks", 1, lambda ir, bodies: pass_verify.task_handles(ir, input_stage)),
            ("moves", 1, lambda ir, bodies: ownership_verify.verify_moves(ir, input_stage + " ownership replay")),
        ]
    return steps


def serial(ir, stage, input_stage=None):
    """The same audit through the entry points a backend uses for IR it was given."""
    pass_verify.structural(ir, stage)
    if input_stage is not None:
        pass_verify.concrete_calls(ir, input_stage)
        pass_verify.task_handles(ir, input_stage)
        ownership_verify.verify_moves(ir, input_stage + " ownership replay")


def _statements(fn):
    count, pending = 1, [fn.children]
    while pending:
        body = pending.pop()
        count += len(body)
        for node in body:
            attrs = node.attrs
            for key in ("body", "else"):
                if key in attrs:
                    pending.append(attrs[key])
    return count


def shares(weights, whole=0.0, workers=2):
    """Positions for each process. The last one has `whole` of the total to do besides."""
    load, taken = [0] * (workers - 1) + [whole * sum(weights)], [set() for _ in range(workers)]
    for position in sorted(range(len(weights)), key=lambda at: (-weights[at], at)):
        worker = load.index(min(load))
        load[worker] += weights[position]
        taken[worker].add(position)
    return tuple(map(frozenset, taken))


def _kib(path, key):
    with open(path, encoding="ascii") as source:
        return next(int(line.split()[1]) for line in source if line.startswith(key))


def _group_limits(name):
    """(folder, contents) of this limit file in every cgroup of this process that has one."""
    with open("/proc/self/cgroup", encoding="utf-8") as source:
        path = next((line[3:].strip() for line in source if line.startswith("0::")), None)
    while path is not None:
        folder = f"/sys/fs/cgroup{path.rstrip('/')}"
        try:
            with open(f"{folder}/{name}", encoding="ascii") as source:
                yield folder, source.read().split()
        except FileNotFoundError:
            pass  # the root group has no limit file
        path = os.path.dirname(path) if path.strip("/") else None


def cpu_quota():
    """CPUs the cgroups of this process may use at once, or None without a known limit.

    Affinity does not show it: a job limited to one CPU can be scheduled on all.
    """
    try:
        return min((int(quota) / int(period) for _, (quota, period) in _group_limits("cpu.max") if quota != "max"),
                   default=None)
    except (OSError, ValueError):
        return None


def memory_room():
    """KiB this process and its children may still take, by the machine and by every cgroup limit."""
    room = [_kib("/proc/meminfo", "MemAvailable:")]
    for folder, (limit,) in _group_limits("memory.max"):
        if limit != "max":
            with open(f"{folder}/memory.current", encoding="ascii") as source:
                used = int(source.read())
            with open(f"{folder}/memory.stat", encoding="ascii") as source:
                # The kernel drops these file pages before it refuses memory.
                used -= next(int(line.split()[1]) for line in source if line.startswith("inactive_file "))
            room.append((int(limit) - used) // 1024)
    return min(room)


def _slow(weights):
    """Why several processes cannot pay off here. `force` skips only these."""
    if sum(weights) < MINIMUM_STATEMENTS:
        return "too little work"
    if _usable_cpus() < 2:
        return "needs two CPUs"
    return None


def _usable_cpus():
    quota = cpu_quota()
    cpus = len(os.sched_getaffinity(0))
    return cpus if quota is None else min(cpus, int(quota))


_HOST_UNMET = {
    "platform": "needs fork on Linux",
    "worker": "already in a worker process",
    "threads": "the process has other threads",
    "threads unknown": "the threads of the process cannot be counted",
    "SIGCHLD ignored": "SIGCHLD is ignored",
}


def _host_unmet():
    refusal = fork_refusal()
    return None if refusal is None else _HOST_UNMET[refusal]


def _affordable():
    """Processes whose memory fits if every child came to own a copy of every page."""
    try:
        return memory_room() // _kib("/proc/self/status", "VmRSS:")
    except (OSError, ValueError, StopIteration):
        return 0  # an unknown limit may be a small one


def _program_unmet(ir):
    from crank_lang.ir.ir import ProgramIR
    if not pass_verify.enabled():
        return "verification is not enabled"
    if type(ir) is not ProgramIR or type(ir.functions) is not dict or not ir.binding_info:
        return "not a bound program"
    if ir.native_providers:
        # verify_ir ends with a callback-effect replay over the whole program.
        return "the program has native providers"
    if frozenset(pass_verify.structural.__code__.co_names) != STRUCTURAL_NAMES:
        return "the structural audit has changed"
    return None


class _Worker:
    def __init__(self, ir, rounds, taken, process):
        self.ir, self.rounds, self.process, self.whole = ir, rounds, process, process == len(taken[0]) - 1
        self.shares = [share[process] for share in taken]
        self.bodies, self.done, self.cpu = SharedBodies(), [], []

    def run(self, at):
        started = time.process_time()
        for name, loops, replay in self.rounds[at]:
            if not loops:
                if self.whole:
                    replay(self.ir, self.bodies)
                    self.done.append([name, "whole"])
                continue
            view = copy(self.ir)
            view.functions = _Share(self.ir.functions, self.shares[at])
            replay(view, self.bodies)
            self.done.append([name, view.functions.iterated])
        self.cpu.append(time.process_time() - started)


def _complete(steps, records, count):
    """Whether the processes together ran every step on every function exactly once.

    Reads only what was iterated, not what each process was asked to do.
    """
    for name, loops, _ in steps:
        found = [visited for record in records for step, visited in record if step == name]
        if not loops:
            if found != ["whole"]:
                return False
        elif (len(found) != len(records) or any(len(visited) != loops for visited in found)
              or any(sorted(at for visited in found for at in visited[loop]) != list(range(count)) for loop in range(loops))):
            return False
    return True


def _describe(error):
    return f"{type(error).__name__}: {error}"


def _child(worker, commands, reports, timeout):
    """Never returns, never flushes the caller's buffers and never raises into its frames."""
    status = 1
    try:
        # Ends the child if the caller died or a replay does not finish.
        signal.signal(signal.SIGALRM, signal.SIG_DFL)
        signal.setitimer(signal.ITIMER_REAL, timeout)
        gc.disable()
        try:
            worker.run(0)
            os.write(reports, b"ready\n")
            if os.read(commands, 1) != b"g":
                return
            worker.run(1)
            report = {"done": worker.done, "cpu": worker.cpu}
        except (MemoryError, RecursionError) as error:
            report = {"unavailable": _describe(error)}
        except Exception as error:
            report = {"rejected": _describe(error)}
        data = json.dumps(report).encode() + b"\n"
        while data:
            data = data[os.write(reports, data):]
        status = 0
    finally:
        os._exit(status)


class _Reports:
    """Lines from the child, until the deadline."""

    def __init__(self, source, deadline):
        self.source, self.deadline, self.held = source, deadline, b""

    def _read(self):
        left = self.deadline - time.monotonic()
        if left <= 0 or not select.select([self.source], [], [], left)[0]:
            raise _Unavailable("the child did not finish in time")
        return os.read(self.source, 1 << 16)

    def line(self):
        while b"\n" not in self.held:
            data = self._read()
            if not data:
                raise _Unavailable("the child ended without a report")
            self.held += data
        line, self.held = self.held.split(b"\n", 1)
        return line

    def end(self):
        """Wait until the child closes the pipe, which it does only by ending."""
        if self.held or self._read():
            raise _Unavailable("unexpected report")


def _report(line):
    try:
        report = json.loads(line)
    except ValueError:
        raise _Unavailable("unreadable report") from None
    if not isinstance(report, dict):
        raise _Unavailable("unreadable report")
    if "rejected" in report:
        raise _Rejected(report["rejected"])
    if "unavailable" in report:
        raise _Unavailable(f"child: {report['unavailable']}")
    return report


def _own(worker, at):
    try:
        worker.run(at)
    except (MemoryError, RecursionError) as error:
        raise _Unavailable(_describe(error)) from None
    except Exception as error:
        raise _Rejected(_describe(error)) from None


def _reap(pid, kill):
    if kill:
        try:
            os.kill(pid, signal.SIGKILL)  # Not reaped yet, so the number is still this child's.
        except ProcessLookupError:
            pass  # reaped behind our back; it is gone, which is all that matters here
    try:
        return os.waitpid(pid, 0)[1]
    except ChildProcessError:
        return None


class _Child:
    """One forked process, its report pipe and the pipe that starts its second round."""

    def __init__(self, worker, siblings, deadline, timeout):
        self.pid, self.pipes = None, []
        try:
            self.pipes += os.pipe()
            self.pipes += os.pipe()
            self.pid = os.fork()
        except OSError as error:
            self.close()
            raise _Unavailable(_describe(error)) from None
        reports, send, commands, self.go = self.pipes
        if self.pid == 0:
            try:
                mark_worker()
                # A sibling must see its pipe end when the caller dies.
                for end in (reports, self.go, *(end for sibling in siblings for end in sibling.pipes)):
                    os.close(end)
            except BaseException:
                os._exit(1)
            _child(worker, commands, send, timeout)
        self.pipes = [reports, self.go]
        os.close(send)
        os.close(commands)
        self.reports = _Reports(reports, deadline)

    def ready(self):
        line = self.reports.line()
        if line != b"ready":
            _report(line)
            raise _Unavailable("unexpected report")

    def proceed(self):
        try:
            os.write(self.go, b"g")
        except OSError as error:
            raise _Unavailable(_describe(error)) from None

    def finish(self):
        report = _report(self.reports.line())
        # The child can stop between its report and its end. Its report is then
        # dropped, although it is complete: a report counts only with the status
        # 0 of its process, the one sign that nothing went wrong after it. Two
        # rules for evidence would only save time in a case that hardly occurs.
        # On a timeout close() kills the child, so the pid must stay known here.
        self.reports.end()
        # The child is past the point where a signal could stop it.
        pid, self.pid = self.pid, None
        status = _reap(pid, kill=False)
        if status != 0:
            raise _Unavailable(f"the child ended with status {status}")
        return report

    def close(self):
        pid, self.pid = self.pid, None
        if pid:
            _reap(pid, kill=True)
        while self.pipes:
            os.close(self.pipes.pop())


def _attempt(ir, steps, taken, timeout):
    # The second round starts only when every process finished the first.
    rounds = steps[:1], steps[1:]
    caller, *others = (_Worker(ir, rounds, taken, process) for process in range(len(taken[0])))
    deadline = time.monotonic() + timeout
    children, collecting = [], gc.isenabled()
    # A collection would write to, and so copy, every page of the program.
    gc.disable()
    try:
        # The whole-program process is the last share and has the most to do later: fork it first.
        for worker in reversed(others):
            children.append(_Child(worker, children, deadline, timeout))
        _own(caller, 0)
        for child in children:
            child.ready()
        for child in children:
            child.proceed()
        _own(caller, 1)
        reports = [child.finish() for child in children]
        if not _complete(steps, [caller.done, *(report["done"] for report in reports)], len(ir.functions)):
            raise _Unavailable("a replay did not visit its functions exactly once")
        return tuple(caller.cpu), *(tuple(report["cpu"]) for report in reversed(reports))
    finally:
        for child in children:
            child.close()
        if collecting:
            gc.enable()


def verify(ir, stage, input_stage=None, *, workers=2, force=False, timeout=60.0):
    """Audit finished IR as `serial` does and say how it was done. Raises what `serial` raises.

    workers is the most processes to use, this one included. Fewer run if the
    memory or, without force, the CPUs do not suffice. force skips the
    prerequisites about speed, never those about safety.
    """
    if type(workers) is not int or not 1 <= workers <= MAXIMUM_WORKERS:
        raise ValueError(f"expected one to {MAXIMUM_WORKERS} workers")
    rejected = taken = None
    reason = "one worker requested" if workers == 1 else _program_unmet(ir)
    if reason is None:
        try:
            weights = [_statements(fn) for fn in ir.functions.values()]
        except Exception as error:
            reason = f"malformed body ({_describe(error)})"
        else:
            reason = "too little work" if len(weights) < 2 else _host_unmet() or (None if force else _slow(weights))
    if reason is None:
        workers = min(workers, len(weights), _affordable(), workers if force else _usable_cpus())
        if workers < 2:
            reason = "too little free memory"
    if reason is None:
        taken = shares(weights, 0.0, workers), shares(weights, WHOLE_SHARES[input_stage is not None], workers)
        # Every function must be in one share, whatever chose them.
        if any(sorted(at for share in split for at in share) != list(range(len(weights))) for split in taken):
            raise AssertionError("the shares do not partition the program")
        try:
            cpu = _attempt(ir, _steps(stage, input_stage), taken, timeout)
        except _Unavailable as error:
            reason = str(error)
        except _Rejected as error:
            reason = rejected = str(error)
        else:
            names = tuple(ir.functions)
            return Outcome("parallel", "", tuple(tuple(tuple(names[at] for at in sorted(share)) for share in split)
                                               for split in taken), cpu)
    serial(ir, stage, input_stage)
    if rejected is not None:
        raise ParallelDisagreement(f"{stage}: only the parallel audit rejected this program: {rejected}")
    return Outcome("serial", reason)
