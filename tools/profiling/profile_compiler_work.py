"""Per-function compiler-work report: deterministic counts, no clock reads.

Run from the checkout root on real project inputs:

    python3 tools/profiling/profile_compiler_work.py \
        applications/kv/main.crk --output outputs/compiler-work/kv.json

The report (format ``unified.compiler-work.v1``) answers "how much work did the
compiler do for each function" in units that do not depend on host load.

Definitions
-----------
source function
    One ``fn`` or ``test`` declaration of the checked program, named as the
    checker names it (imported names carry their module prefix).
``ast_nodes``
    Distinct ``Node`` objects reachable from the checked declaration through
    ``children`` and through ``attrs`` values (lists, tuples and dicts are
    followed). Each object counts once, however many edges reach it. Counted
    after source checking and before lowering.
visit
    One call of a per-node dispatch entry while a compiler-profile phase is
    open. Three entries are counted, each exactly once per call:
    ``Checker._expr`` (kind ``expr``), ``Checker.stmt`` (kind ``stmt``) and
    ``Lowerer.node`` (kind ``lower``). ``Checker.expr`` is not counted: it
    forwards to ``_expr``, so counting both would double every expression.
``visits`` / ``unique_nodes``
    Calls, and distinct node objects among those calls, per pass. A ratio
    above one is repeated work on the same node object. The pass is the
    innermost open phase of the existing ``CompilerProfiler``:
    ``checking`` (source functions), ``specialization`` and
    ``specialization checking`` (concrete instances).
instance
    One entry of ``ProgramIR.functions``: a concrete function the backends
    receive. ``comptime_arguments`` is empty for a plain function. A generic
    source function has one instance per distinct compile-time argument list
    and none when it is never called.
``ir_nodes``
    Distinct ``Node`` objects reachable from the instance after lowering has
    finished (drops inserted), with the same walk as ``ast_nodes``.
``c_bytes``
    UTF-8 bytes of the instance's definition in the single generated C
    source, as placed by ``CBackend.placed``. The native per-module units
    repeat each definition; only the final single-source placement is kept,
    so a definition counts once. The backend may place fewer
    instances than were lowered; one it does not place has ``c_emitted``
    false and zero bytes, though it was lowered and checked. ``totals.c_unattributed_bytes`` is the rest
    of that source (prelude, declarations, helpers, entry), so the two always
    add up to ``totals.c_source_bytes``.
``specialized_instances`` (per function) / ``in_function_table``
    The number of instances lowered from the source function: one for a
    plain function that is lowered, the number of distinct compile-time
    argument lists for a generic one. ``totals.specialized_instances`` counts
    only instances with compile-time arguments. ``in_function_table`` is
    false for a declaration the checker walked but did not keep in its
    function table, so it can have no instance.
``functions_checked``
    Source functions, or instances, with at least one checker visit in the
    named pass.
``input_lines``
    Newlines in the entry file only, not in the modules it imports.
``<module>``
    Visits made while no function was current (constants, declarations).

Limits: the ownership, liveness, origin, arena, drop and verification passes
and the emitters use their own walkers and are not counted as visits. Output
bytes are the C emission shared by the native and Clang Wasm targets; Direct
Wasm bytes are not attributed per function. The reference interpreter emits
nothing. Instrumentation replaces three methods for the duration of one
compile and restores them; the compiler sources are not edited and the
emitted C is compared with an uninstrumented emission of the same input.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from hashlib import sha256
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

FORMAT = "unified.compiler-work.v1"
MODULE = "<module>"
CHECK_PASSES = ("checking", "specialization checking")
LOWER_PASS = "specialization"
VISIT_ENTRIES = {"expr": "Checker._expr", "stmt": "Checker.stmt", "lower": "Lowerer.node"}


class WorkError(Exception):
    """The input did not compile, or the report failed one of its own checks."""


def count_nodes(root):
    """Distinct Node objects reachable from root; an object counts once."""
    from crank_lang.frontend.frontend import Node
    seen = set()
    pending = [root]
    while pending:
        value = pending.pop()
        kind = type(value)
        if kind is Node:
            if id(value) in seen:
                continue
            seen.add(id(value))
            pending.extend(value.children)
            pending.extend(value.attrs.values())
        elif kind is list or kind is tuple:
            pending.extend(value)
        elif kind is dict:
            pending.extend(value.values())
    return len(seen)


class _Visits:
    """Counts dispatch calls per (pass, function, kind) while installed."""

    def __init__(self, profiler):
        self.profiler = profiler
        self.calls = {}      # (pass, function, kind) -> calls
        self.nodes = {}      # (pass, function) -> {id(node): node}; the node is kept alive
        self.totals = {}     # (pass, kind) -> calls, counted independently of `calls`
        self.unphased = 0
        self.owners = {}     # name -> the declaration that was current, first seen
        self.lowerers = []

    def record(self, kind, function, node):
        stack = self.profiler.stack
        if not stack:
            self.unphased += 1
            return
        name = stack[-1].name
        key = (name, function, kind)
        self.calls[key] = self.calls.get(key, 0) + 1
        self.totals[name, kind] = self.totals.get((name, kind), 0) + 1
        self.nodes.setdefault((name, function), {})[id(node)] = node

    @contextmanager
    def installed(self):
        from crank_lang.frontend.frontend import Checker
        from crank_lang.ir.ir import Lowerer
        original = (Checker._expr, Checker.stmt, Lowerer.node, Lowerer.lower)
        record = self.record

        def current(checker):
            function = getattr(checker, "current", None)
            if function is None:
                return MODULE
            self.owners.setdefault(function.value, function)
            return function.value

        def _expr(checker, n, *args, **kwargs):
            record("expr", current(checker), n)
            return original[0](checker, n, *args, **kwargs)

        def stmt(checker, n, *args, **kwargs):
            record("stmt", current(checker), n)
            return original[1](checker, n, *args, **kwargs)

        def node(lowerer, n, mapping):
            function = lowerer._active_source_function
            record("lower", MODULE if function is None else function.value, n)
            return original[2](lowerer, n, mapping)

        def lower(lowerer):
            self.lowerers.append(lowerer)
            return original[3](lowerer)

        Checker._expr, Checker.stmt, Lowerer.node, Lowerer.lower = _expr, stmt, node, lower
        try:
            yield self
        finally:
            Checker._expr, Checker.stmt, Lowerer.node, Lowerer.lower = original

    def work(self, name, function, kinds):
        visits = sum(self.calls.get((name, function, kind), 0) for kind in kinds)
        return {"visits": visits, "unique_nodes": len(self.nodes.get((name, function), ()))}


def _load(path):
    from crank_lang.frontend.frontend import Fault
    from crank_lang.frontend.modules import ModuleLoader
    _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(path)
    if diagnostics:
        d = diagnostics[0]
        raise Fault(d.code, d.message, d.token, d.hint)
    return checker


def _emit(ir, record=None):
    """The single generated C source; record(name, text) sees each placed definition."""
    from crank_lang.backends.c.backend import CBackend
    backend = CBackend(ir, profile="hosted")
    if record is not None:
        placed = backend.placed

        def observe(fn, text):
            result = placed(fn, text)
            record(fn.value, result)
            return result
        backend.placed = observe
    source, _ = backend.generate()
    return source


def _site(token, base):
    file = str(getattr(token, "file", "") or "")
    try:
        file = Path(file).resolve().relative_to(base).as_posix() if file else ""
    except ValueError:
        file = Path(file).name  # outside the checkout: no host path in the report
    return {"file": file, "line": getattr(token, "line", 0)}


def measure(path, *, base=ROOT):
    """Compile path once under instrumentation and return its report."""
    from crank_lang.frontend.frontend import Fault
    from crank_lang.ir.ir import lower
    from crank_lang.support.compiler_profile import CompilerProfiler
    path = Path(path).resolve()
    source_lines = None
    profiler = CompilerProfiler()
    visits = _Visits(profiler)
    try:
        with profiler, visits.installed():
            checker = _load(path)
            sources = {name: fn for name, fn in checker.functions.items()}
            tests = [n for n in checker.program.children if n.kind == "test"]
            # Declarations the checker walked without keeping them in its function
            # table (unused error-text functions, generic templates checked once).
            checked_only = {name: fn for name, fn in visits.owners.items()
                            if name not in sources and fn.kind == "fn"}
            sources.update(checked_only)
            ast_nodes = {name: count_nodes(fn) for name, fn in sources.items()}
            test_nodes = [count_nodes(test) for test in tests]
            ir = lower(checker, stable_bindings=True)
    except Fault as fault:
        d = fault.diagnostic
        raise WorkError(f"{path}: {d.code} {d.message}") from None
    if visits.unphased:
        raise WorkError("a counted visit ran outside every compiler-profile phase")
    if len(visits.lowerers) != 1:
        raise WorkError(f"expected one lowering, saw {len(visits.lowerers)}")
    lowerer = visits.lowerers[0]

    # Output bytes: the last placement of each definition is the single-source one.
    placed = {}
    c_source = _emit(ir, lambda name, text: placed.__setitem__(name, text))
    if not set(placed) <= set(ir.functions):
        raise WorkError("C emission placed a function that lowering did not produce")
    missing = [name for name, text in placed.items() if text not in c_source]
    if missing:
        raise WorkError(f"definition of {missing[0]} is not a span of the generated C source")
    # An instance the backend does not place emits nothing.
    c_bytes = {name: len(placed[name].encode()) if name in placed else 0 for name in ir.functions}
    c_total = len(c_source.encode())

    # Instance -> source function and compile-time arguments.
    origin = {key: (name, [f"{param}={value}" for param, value in arguments])
              for (name, arguments), key in lowerer.specializations.items()}
    test_index = {}
    for index, test in enumerate(tests):
        test_index[f"__test_{index}"] = test_index[f"__test_{index}_body"] = index

    instances, by_source = [], {}
    for key, fn in ir.functions.items():
        source, arguments = origin.get(key, (None, []))
        row = {"name": key, "source": source, "comptime_arguments": arguments,
               "ir_nodes": count_nodes(fn),
               "specialization": visits.work(LOWER_PASS, key, ("lower",)),
               "specialization_checking": visits.work(CHECK_PASSES[1], key, ("expr", "stmt")),
               "c_emitted": key in placed, "c_bytes": c_bytes[key]}
        if source is None and key in test_index:
            row["test"] = tests[test_index[key]].value
        row.update(_site(fn.token, base))
        instances.append(row)
        if source is not None:
            by_source.setdefault(source, []).append(key)

    functions = []
    for name, fn in sources.items():
        if fn.attrs.get("foreign") and not fn.attrs.get("callback"):
            continue
        keys = by_source.get(name, [])
        row = {"name": name, "generic": any(p.attrs.get("comptime") for p in fn.attrs.get("params", ())),
               "in_function_table": name not in checked_only,
               "ast_nodes": ast_nodes[name],
               "checking": visits.work(CHECK_PASSES[0], name, ("expr", "stmt")),
               "specialized_instances": len(keys), "instances": keys,
               "ir_nodes": sum(row["ir_nodes"] for row in instances if row["source"] == name),
               "c_bytes": sum(c_bytes[key] for key in keys)}
        row.update(_site(fn.token, base))
        functions.append(row)
    test_rows = []
    for index, test in enumerate(tests):
        row = {"name": test.value, "ast_nodes": test_nodes[index],
               "checking": visits.work(CHECK_PASSES[0], test.value, ("expr", "stmt")),
               "instances": [key for key in ir.functions if test_index.get(key) == index]}
        row.update(_site(test.token, base))
        test_rows.append(row)

    listed = {(CHECK_PASSES[0], row["name"]) for row in functions + test_rows}
    listed |= {(name, row["name"]) for row in instances for name in (LOWER_PASS, CHECK_PASSES[1])}
    other = {}
    for (name, function, kind), calls in sorted(visits.calls.items()):
        if (name, function) not in listed:
            slot = other.setdefault(f"{name}/{function}", {"visits": 0, "unique_nodes": 0})
            slot["visits"] += calls
            slot["unique_nodes"] = len(visits.nodes[name, function])

    by_pass = {}
    for (name, kind), calls in sorted(visits.totals.items()):
        slot = by_pass.setdefault(name, {"visits": 0, "by_kind": {}, "unique_nodes": 0})
        slot["visits"] += calls
        slot["by_kind"][kind] = calls
    for (name, function), nodes in visits.nodes.items():
        by_pass[name]["unique_nodes"] += len(nodes)

    def checked(name, rows, field):
        return sum(1 for row in rows if row[field]["visits"])

    try:
        source_lines = path.read_bytes().count(b"\n")
    except OSError:
        pass
    report = {
        "format": FORMAT,
        "input": _site(type("T", (), {"file": str(path), "line": 0})(), base)["file"],
        "input_lines": source_lines,
        "visit_entries": VISIT_ENTRIES,
        "totals": {
            "source_functions": len(functions), "tests": len(test_rows),
            "ast_nodes": sum(row["ast_nodes"] for row in functions + test_rows),
            "functions_checked": checked(CHECK_PASSES[0], functions + test_rows, "checking"),
            "instances": len(instances),
            "specialized_instances": sum(1 for row in instances if row["comptime_arguments"]),
            "instances_checked": checked(CHECK_PASSES[1], instances, "specialization_checking"),
            "instances_emitted": len(placed),
            "ir_nodes": sum(row["ir_nodes"] for row in instances),
            "passes": by_pass,
            "c_source_bytes": c_total,
            "c_function_bytes": sum(c_bytes.values()),
            "c_unattributed_bytes": c_total - sum(c_bytes.values()),
            "c_source_sha256": sha256(c_source.encode()).hexdigest(),
        },
        "functions": functions, "tests": test_rows, "instances": instances,
        "other_visits": other,
    }
    _verify(report, visits)
    return report, c_source


def _verify(report, visits):
    """Every counted visit appears in exactly one row."""
    rows = {name: 0 for name in (*CHECK_PASSES, LOWER_PASS)}
    for row in report["functions"] + report["tests"]:
        rows[CHECK_PASSES[0]] += row["checking"]["visits"]
    for row in report["instances"]:
        rows[LOWER_PASS] += row["specialization"]["visits"]
        rows[CHECK_PASSES[1]] += row["specialization_checking"]["visits"]
    for key, slot in report["other_visits"].items():
        name = key.split("/", 1)[0]
        rows[name] = rows.get(name, 0) + slot["visits"]
    totals = {name: slot["visits"] for name, slot in report["totals"]["passes"].items()}
    for name in set(rows) | set(totals):
        if rows.get(name, 0) != totals.get(name, 0):
            raise WorkError(f"{name}: rows hold {rows.get(name, 0)} visits, the pass counted {totals.get(name, 0)}")
    if sum(totals.values()) != sum(visits.calls.values()):
        raise WorkError("visit totals disagree with the per-function counts")


def run(path, *, repeat=2, base=ROOT):
    """Measure path `repeat` times and require byte-identical reports and plain emitted C."""
    if repeat < 1:
        raise ValueError("repeat must be at least 1")
    report, c_source = measure(path, base=base)
    text = dumps(report)
    for _ in range(repeat - 1):
        again, repeated_c = measure(path, base=base)
        if repeated_c != c_source:
            raise WorkError("emitted C changed between measurements of the same input")
        if dumps(again) != text:
            raise WorkError("the report changed between two measurements of the same input")
    # The counters must not change what the compiler emits.
    from crank_lang.ir.ir import lower
    if _emit(lower(_load(Path(path).resolve()), stable_bindings=True)) != c_source:
        raise WorkError("instrumented emission differs from an uninstrumented emission")
    report["checks"] = {"measurements": repeat, "repeatable": repeat > 1,
                        "matches_uninstrumented_c": True, "visits_conserved": True}
    return report


def dumps(report):
    return json.dumps(report, indent=2, sort_keys=True) + "\n"


def table(report, limit=15):
    """The most visited functions, for a terminal."""
    totals = report["totals"]
    lines = [f"{report['input']}: {totals['source_functions']} functions, {totals['tests']} tests, "
             f"{totals['instances']} instances ({totals['specialized_instances']} specialized), "
             f"{totals['ast_nodes']} AST nodes, {totals['ir_nodes']} IR nodes, {totals['c_source_bytes']} C bytes"]
    for name, slot in totals["passes"].items():
        lines.append(f"  {name}: {slot['visits']} visits of {slot['unique_nodes']} unique nodes")
    lines.append(f"{'function':40} {'ast':>6} {'check':>7} {'uniq':>6} {'inst':>4} {'ir':>7} {'c bytes':>8}")
    rows = sorted(report["functions"], key=lambda row: (-row["checking"]["visits"], row["name"]))
    for row in rows[:limit]:
        lines.append(f"{row['name'][:40]:40} {row['ast_nodes']:6} {row['checking']['visits']:7} "
                     f"{row['checking']['unique_nodes']:6} {row['specialized_instances']:4} "
                     f"{row['ir_nodes']:7} {row['c_bytes']:8}")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("input", type=Path, help="entry .crk file of a real project")
    parser.add_argument("--output", type=Path, help="write the JSON report here (must not exist)")
    parser.add_argument("--repeat", type=int, default=2,
                        help="measurements that must agree byte for byte (default 2)")
    parser.add_argument("--limit", type=int, default=15, help="rows of the printed table")
    args = parser.parse_args(argv)
    if args.repeat < 1:
        parser.error("--repeat must be at least 1")
    if args.output is not None and args.output.exists():
        parser.error(f"report already exists: {args.output}")
    try:
        report = run(args.input, repeat=args.repeat)
    except WorkError as error:
        print(f"profile_compiler_work: {error}", file=sys.stderr)
        return 1
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with open(args.output, "x") as stream:
            stream.write(dumps(report))
    print(table(report, args.limit))
    return 0


if __name__ == "__main__":
    sys.exit(main())
