"""Opt-in, machine-readable compiler phase evidence.

The profiler is deliberately inert unless a recorder is installed.  Phase
records contain inclusive and exclusive wall time, so nested compiler work can
be attributed without changing compiler results or normal CLI output.
"""
from __future__ import annotations

import gc
import os
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path

try:
    # threading.local is this same type. Every crank invocation imports this
    # module, and a command that starts no thread (help, fmt) needs nothing
    # else of threading, whose import also registers interpreter exit work.
    from _thread import _local as _thread_local
except ImportError:  # an interpreter without the C type: threading's fallback
    from threading import local as _thread_local

_local = _thread_local()


class CompilerProfiler:
    FORMAT = "unified.compiler-profile.v1"

    def __init__(self, destination=None):
        self.destination = Path(destination) if destination else None
        self.events = []
        self.counters = {}
        self._previous = None
        self._closed = False
        self.status = "running"
        self.exit_code = None
        self._next_id = 0
        self.stack = []
        if self.destination is not None:
            import json
            self.destination.parent.mkdir(parents=True, exist_ok=True)
            try:
                fd = os.open(self.destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            except FileExistsError:
                raise ValueError(f"Compiler profile already exists: {self.destination}")
            with os.fdopen(fd, "w") as stream:
                json.dump({"format": self.FORMAT, "status": "running", "exit_code": None,
                           "events": [], "counters": {}}, stream)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())

    def __enter__(self):
        self._previous = getattr(_local, "profiler", None)
        _local.profiler = self
        return self

    def __exit__(self, exc_type, *_):
        if getattr(_local, "profiler", None) is self:
            _local.profiler = self._previous
        self.finish("error" if exc_type else "complete", None if exc_type else 0)

    def finish(self, status="complete", exit_code=0):
        if self.stack:
            raise RuntimeError("Cannot finalize a compiler profile with active phases")
        if getattr(_local, "profiler", None) is self:
            _local.profiler = self._previous
        self.status, self.exit_code = status, exit_code
        self.write()

    def add_counter(self, name, value=1):
        self.counters[name] = self.counters.get(name, 0) + value

    def scope(self, name):
        return _Scope(self, name)

    def write(self):
        if self.destination is None or self._closed:
            return
        self.destination.parent.mkdir(parents=True, exist_ok=True)
        import json
        payload = json.dumps({
            "format": self.FORMAT,
            "status": self.status,
            "exit_code": self.exit_code,
            "events": self.events,
            "counters": self.counters,
        }, indent=2, sort_keys=True) + "\n"
        import tempfile  # only a profile that is written needs it, and it loads shutil and random
        fd, temporary = tempfile.mkstemp(prefix=".compiler-profile-", dir=self.destination.parent)
        try:
            with open(fd, "w") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.destination)
            self._closed = True
        finally:
            Path(temporary).unlink(missing_ok=True)


class _Scope:
    def __init__(self, profiler, name):
        self.profiler, self.name = profiler, name
        self.started = self.child = None

    def __enter__(self):
        self.started = time.perf_counter_ns()
        self.parent = self.profiler.stack[-1] if self.profiler.stack else None
        self.event_id = self.profiler._next_id
        self.profiler._next_id += 1
        self.profiler.stack.append(self)
        return self

    def __exit__(self, exc_type, *_):
        elapsed = time.perf_counter_ns() - self.started
        self.profiler.stack.pop()
        self.profiler.events.append({
            "id": self.event_id,
            "phase": self.name,
            "parent_id": self.parent.event_id if self.parent else None,
            "inclusive_ns": elapsed,
            "exclusive_ns": max(0, elapsed - (self.child or 0)),
            "error": exc_type is not None,
        })
        if self.profiler.stack:
            self.profiler.stack[-1].child = (self.profiler.stack[-1].child or 0) + elapsed


# No per-phase generator or stack frame when profiling is disabled.
_inactive = nullcontext()


def phase(name):
    profiler = getattr(_local, "profiler", None)
    return _inactive if profiler is None else _record_phase(profiler, name)


@contextmanager
def _record_phase(profiler, name):
    with profiler.scope(name):
        yield


@contextmanager
def collector_paused():
    """Suspend cyclic collection for the duration of one compile request.

    A request builds a tree that stays reachable until it ends, so collections
    in between only re-traverse live objects. Cycles dropped meanwhile are
    reclaimed by the first collection after the caller's setting is restored.
    """
    enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if enabled:
            gc.enable()


def active():
    return getattr(_local, "profiler", None)


def install_from_environment():
    """Install the CLI recorder when UNI_COMPILER_PROFILE is set."""
    destination = os.environ.get("UNI_COMPILER_PROFILE")
    if not destination:
        return None
    profiler = CompilerProfiler(destination)
    os.environ.pop("UNI_COMPILER_PROFILE", None)
    profiler.__enter__()
    return profiler
