"""How many processes one compiler request may use, and when a silent worker is given up.

The parallel engines ask here, so that together they never use more than one budget: the phases run one
after another, and a forked worker has no budget of its own.
"""
import os
import signal
import sys
import time

# A worker that used no CPU for this long is taken for stopped. CPU time, not elapsed time, tells it from a
# slow one: a large module on a busy machine still gets a clock tick (10 ms) now and then, even with a
# thousandth of a CPU. A wrong guess repeats work in the caller and never changes a result.
STALL_SECONDS = 10.0
# The most the caller waits for one worker without an answer, however busy it looks. Emitting 30,000 lines takes
# seconds, so only a worker that will never end reaches this.
WAIT_SECONDS = 300.0

_in_worker = False


def mark_worker():
    """Called in a forked worker: it must not start workers of its own."""
    global _in_worker
    _in_worker = True


def in_worker(): return _in_worker


def fork_refusal():
    """Why this process must not fork workers, or None."""
    if sys.platform != "linux" or not hasattr(os, "fork"): return "platform"
    if _in_worker: return "worker"
    # A lock that another thread holds stays locked in the child. Python does not know the threads of
    # native libraries, but the kernel lists them.
    try: threads = len(os.listdir("/proc/self/task"))
    except OSError: return "threads unknown"  # so they cannot be ruled out
    if threads != 1: return "threads"
    # The kernel then reaps children itself, and a worker's number may already belong to another process.
    if signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN: return "SIGCHLD ignored"
    return None


def budget(requested):
    """The processes this request may use, the caller included: 1 where forking is unsafe or no CPU is spare."""
    if type(requested) is not int or requested < 1: raise ValueError("the number of processes must be a whole number of at least 1")
    if requested == 1 or fork_refusal() is not None: return 1
    from crank_lang.ir.parallel_verify import cpu_quota
    cpus, quota = len(os.sched_getaffinity(0)), cpu_quota()
    if quota is not None: cpus = min(cpus, int(quota))
    return max(1, min(requested, cpus))


def _cpu_ticks(pid):
    """The CPU time a process has used, or None if it is gone."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as source: fields = source.read().rpartition(b")")[2].split()
    except OSError: return None
    return int(fields[11]) + int(fields[12])


class Patience:
    """How much longer to wait for one worker. Create it when the worker starts."""
    def __init__(self, pid):
        self.pid, self.ticks = pid, _cpu_ticks(pid)
        self.answered()

    def answered(self):
        """The worker sent something, so both limits start again."""
        self.moved, self.end = time.monotonic(), None

    def left(self):
        """Seconds to wait before asking again. 0 means: take what is there, then give the worker up."""
        now, ticks = time.monotonic(), _cpu_ticks(self.pid)
        if ticks != self.ticks: self.ticks, self.moved = ticks, now
        # Counted from the first wait: until then the caller had work of its own.
        if self.end is None: self.end = now + WAIT_SECONDS
        return max(0.0, min(self.moved + STALL_SECONDS, self.end) - now)
