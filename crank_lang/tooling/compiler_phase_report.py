"""Compiler phase report for crank profile --compiler.

Aggregates compiler_profile events by phase. With memory=True each phase also
carries its tracemalloc peak (Python heap only; tracing slows the compile, so
do not read times from a memory run).
"""
import tempfile
import tracemalloc
from pathlib import Path

from crank_lang.support.compiler_profile import CompilerProfiler, _Scope

SCHEMA = "uni.profile.compiler"
VERSION = 1


class _MemoryScope(_Scope):
    def __enter__(self):
        parent = self.profiler.stack[-1] if self.profiler.stack else None
        if parent is not None: parent.peak = max(parent.peak, tracemalloc.get_traced_memory()[1])
        tracemalloc.reset_peak()
        self.peak = 0
        return super().__enter__()

    def __exit__(self, *error):
        peak = max(self.peak, tracemalloc.get_traced_memory()[1])
        tracemalloc.reset_peak()
        super().__exit__(*error)
        self.profiler.events[-1]["peak_bytes"] = peak
        if self.profiler.stack: self.profiler.stack[-1].peak = max(self.profiler.stack[-1].peak, peak)


class _MemoryProfiler(CompilerProfiler):
    def scope(self, name): return _MemoryScope(self, name)


def profile_compiler(path, memory=False):
    """Compile PATH to a native program in a scratch directory and report phases."""
    from crank_lang.backends.c.backend import build
    from crank_lang.support.compiler_profile import phase
    from crank_lang.frontend.modules import compile_path
    profiler = (_MemoryProfiler if memory else CompilerProfiler)()
    if memory: tracemalloc.start()
    try:
        with tempfile.TemporaryDirectory() as scratch, profiler:
            with phase("compiler invocation"):
                _, checker, diagnostics, _ = compile_path(Path(path))
                if diagnostics: raise ValueError(diagnostics[0].render(Path(path).read_text(), str(path)))
                build(checker, scratch, target="native")
    finally:
        if memory: tracemalloc.stop()
    phases = {}
    for event in profiler.events:
        row = phases.setdefault(event["phase"], {"phase": event["phase"], "calls": 0, "inclusive_ns": 0,
                                                 "exclusive_ns": 0, "peak_bytes": None})
        row["calls"] += 1
        row["inclusive_ns"] += event["inclusive_ns"]
        row["exclusive_ns"] += event["exclusive_ns"]
        if "peak_bytes" in event: row["peak_bytes"] = max(row["peak_bytes"] or 0, event["peak_bytes"])
    rows = sorted(phases.values(), key=lambda row: -row["exclusive_ns"])
    return {"schema": SCHEMA, "version": VERSION, "program": str(path), "memory": memory,
            "total_ns": sum(row["exclusive_ns"] for row in rows), "phases": rows, "counters": profiler.counters}


def render(report):
    lines = [f"compiler profile {report['program']}" + (" (tracemalloc on: times inflated)" if report["memory"] else ""),
             f"{'phase':<44}{'calls':>7}{'inclusive ms':>14}{'exclusive ms':>14}{'peak KiB':>11}"]
    for row in report["phases"]:
        peak = "-" if row["peak_bytes"] is None else f"{row['peak_bytes'] / 1024:.0f}"
        lines.append(f"{row['phase'][:43]:<44}{row['calls']:>7}{row['inclusive_ns'] / 1e6:>14.2f}"
                     f"{row['exclusive_ns'] / 1e6:>14.2f}{peak:>11}")
    lines.append(f"total exclusive: {report['total_ns'] / 1e6:.2f} ms")
    return "\n".join(lines)
