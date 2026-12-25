"""Allocation profiling for Crank programs (crank profile --alloc).

The interpreter profile is exact and backend independent: it observes every
Buffer and owned Arena the interpreter creates, grows or releases, and
attributes each to the call site that produced it. The native profile comes
from a runtime hook compiled only with -DUNI_ALLOC_PROFILE.
"""
import os
import subprocess
import tempfile
from pathlib import Path

from crank_lang.frontend.frontend import ALLOCATOR_NAMES
from crank_lang.interpreter import runtime
from crank_lang.interpreter.runtime import Arena, Buffer, Interpreter

SCHEMA = "uni.profile.alloc"
VERSION = 1
DOMAINS = ("system", "arena")
_WATCHED = frozenset({"data", "capacity", "released", "backing", "budget"})
_FIELDS = ("allocations", "bytes_allocated", "frees", "reallocs", "live_bytes", "peak_live_bytes")


def _row():
    return dict.fromkeys(_FIELDS, 0)


class AllocationProfile:
    def __init__(self):
        self.sites, self.domains = {}, {name: _row() for name in DOMAINS}
        self.total = _row()
        self.records, self.touched = {}, {}

    def _rows(self, site, domain):
        return self.total, self.domains[domain], self.sites.setdefault((*site, domain), _row())

    def _add(self, rows, size):
        for row in rows:
            row["bytes_allocated"] += size
            row["live_bytes"] += size
            row["peak_live_bytes"] = max(row["peak_live_bytes"], row["live_bytes"])

    def allocate(self, key, value, site, domain, size):
        self.records[key] = [value, site, domain, size]
        rows = self._rows(site, domain)
        for row in rows: row["allocations"] += 1
        self._add(rows, size)

    def release(self, key):
        _, site, domain, size = self.records.pop(key)
        for row in self._rows(site, domain):
            row["frees"] += 1
            row["live_bytes"] -= size

    def resize(self, key, size):
        record = self.records[key]
        rows = self._rows(record[1], record[2])
        # Growth holds the old and the new block until the copy completes.
        self._add(rows, size)
        for row in rows:
            row["reallocs"] += 1
            row["live_bytes"] -= record[3]
        record[3] = size

    def report(self, backend, program, live_at_exit):
        def public(row):
            return {name: row[name] for name in _FIELDS if name != "live_bytes"}
        sites = [{"file": file, "line": line, "function": function, "callee": callee, "domain": domain, **public(row)}
                 for (file, line, function, callee, domain), row in self.sites.items()]
        sites.sort(key=lambda row: (-row["bytes_allocated"], row["file"], row["line"], row["callee"]))
        return {"schema": SCHEMA, "version": VERSION, "backend": backend, "program": str(program),
                "totals": {**public(self.total), "live_allocations_at_exit": live_at_exit},
                "domains": {name: public(row) for name, row in self.domains.items()}, "sites": sites,
                "consistent": len(self.records) == live_at_exit}


class ProfilingInterpreter(Interpreter):
    """Interpreter that records allocations without changing execution."""

    def __init__(self, *args, program="", **kwargs):
        self.allocations = AllocationProfile()
        self._program = str(program)
        self._calls, self._functions = [], []
        super().__init__(*args, **kwargs)

    def _site(self):
        node = self._calls[-1] if self._calls else None
        function = self._functions[-1] if self._functions else ""
        if node is None: return (self._program, 0, function, "")
        try: callee = self.checker.call_parts(node)[0]
        except Exception: callee = ""
        return (node.token.file or self._program, node.token.line, function, ALLOCATOR_NAMES.get(callee, callee))

    def _measure(self, value):
        if isinstance(value, Arena):
            return (not value.released and value.backing is None), value.budget, "system"
        if value.released: return False, 0, "system"
        try: stride = 1 if value.element_type is None else self.layouts.layout(value.element_type, "native64").size
        except Exception: stride = 8
        size = value.logical_capacity() * stride
        if value.arena is not None: return True, size, "arena"
        return len(value.data) > 0, size, "system"

    def _reconcile(self):
        profile = self.allocations
        if not profile.touched: return
        touched, profile.touched = profile.touched, {}
        site = None
        for key, value in touched.items():
            exists, size, domain = self._measure(value)
            if key not in profile.records:
                if exists:
                    site = site or self._site()
                    profile.allocate(key, value, site, domain, size)
            elif not exists: profile.release(key)
            elif size != profile.records[key][3]: profile.resize(key, size)

    def call(self, n):
        self._calls.append(n)
        try: return super().call(n)
        finally:
            self._reconcile()
            self._calls.pop()

    # Named parameters: CPython keeps a call with *args on the thread's stack, not on the heap (ProgramFrames).
    def invoke(self, fn, bindings=None, mapping=None):
        self._functions.append(fn.value)
        try: return super().invoke(fn, bindings, mapping)
        finally:
            self._reconcile()
            self._functions.pop()

    def release(self, value, ty=None):
        super().release(value, ty)
        self._reconcile()


def _install(profile):
    def watch(value, name, new):
        object.__setattr__(value, name, new)
        if name in _WATCHED: profile.touched[id(value)] = value
    for cls in (Buffer, Arena): cls.__setattr__ = watch


def _uninstall():
    for cls in (Buffer, Arena):
        if "__setattr__" in cls.__dict__: del cls.__setattr__


def profile_interpreter(path, steps=50_000_000, input_reader=None):
    """Run PATH in the interpreter; return (report, program exit value)."""
    from crank_lang.ir.ir import lower_with_native_evidence
    from crank_lang.frontend.modules import compile_path
    _, checker, diagnostics, _ = compile_path(Path(path))
    if diagnostics: raise ValueError(diagnostics[0].render(Path(path).read_text(), str(path)))
    typed, evidence = lower_with_native_evidence(checker)
    vm = ProfilingInterpreter(typed, lambda line: None, steps, input_reader, lambda data: None, evidence, program=path)
    _install(vm.allocations)
    try:
        value = vm.run()
        vm._reconcile()
    finally: _uninstall()
    return vm.allocations.report("interpreter", path, vm.live), value


def build_native(path, folder):
    """Build PATH with the allocation hook compiled in; return the program."""
    from crank_lang.backends.c import backend
    from crank_lang.backends.c.native_build import host_target
    from crank_lang.frontend.modules import compile_path
    _, checker, diagnostics, _ = compile_path(Path(path))
    if diagnostics: raise ValueError(diagnostics[0].render(Path(path).read_text(), str(path)))
    previous, backend.NATIVE_ALLOC_PROFILE = backend.NATIVE_ALLOC_PROFILE, True
    try: backend.build(checker, folder, target="native")
    finally: backend.NATIVE_ALLOC_PROFILE = previous
    return Path(folder) / host_target().program_name


def profile_native(path, folder, data=b"", timeout=300, *, require_success=False):
    """Totals per domain from the native hook. Call sites are interpreter only;
    a growth is one allocation plus one free; system bytes include the arena
    backing and are block sizes (rounded to 16 when the domain runtime is linked)."""
    program = build_native(path, folder)
    with tempfile.TemporaryDirectory() as scratch:
        out = Path(scratch) / "alloc"
        result = subprocess.run([str(program)], input=data, stdout=subprocess.DEVNULL, timeout=timeout,
                                env={**os.environ, "UNI_ALLOC_PROFILE_OUT": str(out)})
        if require_success and result.returncode:
            raise ValueError(f"allocation workload exited with status {result.returncode}")
        if require_success and not out.exists():
            raise ValueError("missing native allocation profile")
        fields = out.read_text().split() if out.exists() else ["uni-alloc-profile", "1", *["0"] * 8]
    if (fields[:2] != ["uni-alloc-profile", "1"] or len(fields) != 10
            or any(not field.isdecimal() for field in fields[2:])):
        raise ValueError("Unrecognized native allocation profile")
    n = [int(field) for field in fields[2:]]
    domains = {name: {"allocations": n[3 * i], "bytes_allocated": n[3 * i + 1], "frees": n[3 * i + 2],
                      "reallocs": None, "peak_live_bytes": None} for i, name in enumerate(DOMAINS)}
    totals = {"allocations": n[0] + n[3], "bytes_allocated": n[1] + n[4], "frees": n[2] + n[5], "reallocs": None,
              "peak_live_bytes": n[6], "live_allocations_at_exit": n[0] + n[3] - n[2] - n[5]}
    return {"schema": SCHEMA, "version": VERSION, "backend": "native", "program": str(path), "totals": totals,
            "domains": domains, "sites": None, "consistent": True}


def render(report):
    def cell(value): return "-" if value is None else str(value)
    columns = ("allocations", "bytes_allocated", "frees", "reallocs", "peak_live_bytes")
    lines = [f"allocation profile [{report['backend']}] {report['program']}",
             f"{'scope':<44}" + "".join(f"{name:>17}" for name in columns)]
    def line(label, row): lines.append(f"{label[:43]:<44}" + "".join(f"{cell(row[name]):>17}" for name in columns))
    line("total", report["totals"])
    for name, row in report["domains"].items(): line("domain " + name, row)
    for row in report["sites"] or ():
        line(f"{Path(row['file']).name}:{row['line']} {row['function']} {row['callee']} [{row['domain']}]", row)
    lines.append(f"live allocations at exit: {report['totals']['live_allocations_at_exit']}")
    return "\n".join(lines)
