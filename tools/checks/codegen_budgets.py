"""Check code generation budgets in explicitly selected Crank test fixtures.

Use // codegen: native function=NAME bounds==0 for retained bounds checks.
Use // codegen: native function=main allocs==0 to execute a trusted fixture
with the native allocation profiler. system_allocs and arena_allocs select one domain.
Direct Wasm accepts locals and body_bytes, for example
// codegen: direct-wasm function=NAME body_bytes<=95.
Body size includes local declarations, instructions and the final end opcode.
It excludes the size prefix, function signature and debug metadata.
"""
import argparse
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
import sys
import subprocess
import tempfile

from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.shared.wasm_binary import VALTYPE
from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path
from tools.profiling.wasm_instruction_profile import Reader, _imports, sections


ALLOCATION_METRICS = ("allocs", "system_allocs", "arena_allocs")
PROFILE = "hosted"
BACKENDS = {"native": ("native", ("bounds", *ALLOCATION_METRICS)), "direct-wasm": ("wasm", ("locals", "body_bytes"))}
DIRECTIVE = re.compile(r"\s*//\s*codegen\b")
BUDGET = re.compile(r"\s*//\s*codegen:[ \t]+([a-z-]+)[ \t]+function=([A-Za-z_][A-Za-z_0-9]*)"
                    r"[ \t]+([a-z_]+)(==|<=)([0-9]+)[ \t]*")
IGNORED = re.compile(r"/{2,}\s*codegen\b")


@dataclass(frozen=True)
class Budget:
    line: int
    backend: str
    function: str
    metric: str
    comparison: str
    limit: int


class BudgetError(ValueError):
    pass


def prefixed(prefix, error):
    """Attribute every line of an aggregated error to the same origin."""
    return "\n".join(f"{prefix}: {line}" for line in str(error).splitlines() or [""])


def parse_directive(line, text, seen):
    match = BUDGET.fullmatch(text)
    if not match:
        raise BudgetError(f"line {line}: malformed codegen budget")
    backend, function, metric, comparison, limit = match.groups()
    if backend not in BACKENDS:
        raise BudgetError(f"line {line}: unknown backend {backend}")
    if metric not in BACKENDS[backend][1]:
        raise BudgetError(f"line {line}: unsupported metric {metric} for {backend}")
    if metric in ALLOCATION_METRICS and function != "main":
        raise BudgetError(f"line {line}: allocation budgets require function=main")
    key = backend, function, metric
    if key in seen:
        raise BudgetError(f"line {line}: duplicate budget for {backend} {function} {metric}")
    seen.add(key)
    try:
        value = int(limit)
    except ValueError as error:
        raise BudgetError(f"line {line}: invalid codegen limit") from error
    return Budget(line, backend, function, metric, comparison, value)


def parse_budgets(source):
    """Return every budget, or raise one error listing each bad directive."""
    budgets, problems, seen = [], [], set()
    for line, text in enumerate(source.splitlines(), 1):
        if not DIRECTIVE.match(text):
            continue
        try:
            budgets.append(parse_directive(line, text, seen))
        except BudgetError as error:
            problems.append(str(error))
    if problems:
        raise BudgetError("\n".join(problems))
    if not budgets:
        raise BudgetError("fixture has no codegen budgets")
    return budgets


def split_line(text):
    """Return code with literals masked and the trailing comment, if any."""
    code = []
    quote, escaped = "", False
    for index, char in enumerate(text):
        if escaped:
            escaped = False
        elif quote:
            if char == "\\":
                escaped = True
            elif char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        elif text.startswith("//", index):
            return "".join(code), text[index:]
        else:
            code.append(char)
            continue
        code.append(" ")
    return "".join(code), ""


def directive_warnings(source, budgets):
    """List targets that look budgeted but are not measured, as (line, text).

    A directive counts only on its own // comment line. One written after
    code or as a /// doc comment is skipped without any error, as is a
    function= name with no fn declaration until measurement resolves it.
    """
    warnings, code = [], []
    for line, text in enumerate(source.splitlines(), 1):
        body, comment = split_line(text)
        code.append(body)
        if not DIRECTIVE.match(text) and IGNORED.match(comment):
            warnings.append((line, "ignored codegen directive, write it on its own // comment line"))
    declared = set(re.findall(r"\bfn\s+(\w+)", "\n".join(code)))
    for budget in budgets:
        if budget.function not in declared:
            warnings.append((budget.line, f"function={budget.function} has no fn declaration in this fixture"))
    return sorted(warnings)


def resolve_function(functions, fixture, name):
    """Match the fixture's source function and require one concrete instance."""
    matches = [
        key for key, fn in functions.items()
        if fn.token.file and Path(fn.token.file).resolve() == fixture
        and (key.rsplit("__ct_", 1)[0] if fn.attrs.get("specialization_identity") else key) == name
    ]
    if len(matches) != 1:
        raise BudgetError(f"function {name} has {len(matches)} specializations in {fixture.name}, expected one")
    return matches[0]


class NativeBounds(CBackend):
    """Count sites when native lowering emits them, per concrete body."""

    def __init__(self, checker):
        super().__init__(checker, profile=PROFILE)
        self.counts = {}
        self.current_function = None

    def reset_bounds_facts(self, fn, index=None):
        self.current_function = fn.value
        self.counts[fn.value] = 0
        super().reset_bounds_facts(fn, index)

    def note_kept_check(self, node, base, index):
        self.counts[self.current_function] += 1
        super().note_kept_check(node, base, index)

    def line(self, text):
        if text.startswith("uni_range("):
            self.counts[self.current_function] += 1
        super().line(text)

    def trap(self, code, message):
        if code == "R004":
            self.counts[self.current_function] += 1
        return super().trap(code, message)


def wasm_body_metrics(binary):
    """Measure each final function body, excluding the LEB size prefix."""
    module = {}
    for kind, payload in sections(binary):
        if kind in (2, 3, 10):
            if kind in module:
                raise BudgetError(f"duplicate Direct Wasm section {kind}")
            module[kind] = payload
    if 10 not in module:
        raise BudgetError("Direct Wasm module lacks a code section")
    imported, _ = _imports(module.get(2, b"\x00"))
    functions = Reader(module.get(3, b"\x00"))
    defined = functions.leb()
    for _ in range(defined):
        functions.leb()  # type index
    code = Reader(module[10])
    if functions.position != functions.end or code.leb() != defined:
        raise BudgetError("Direct Wasm functions and code bodies disagree")
    counts = {}
    for index in range(defined):
        body = Reader(code.take(code.leb()))
        count = 0
        for _ in range(body.leb()):
            count += body.leb()
            local_type = body.take(1)
            if local_type not in VALTYPE.values() and local_type != b"\x7b":  # v128
                raise BudgetError("unsupported Direct Wasm local type")
        if body.position == body.end or body.data[-1] != 0x0b:
            raise BudgetError("incomplete Direct Wasm function body")
        counts[len(imported) + index] = {"locals": count, "body_bytes": body.end}
    if code.position != code.end:
        raise BudgetError("trailing bytes in Direct Wasm code section")
    return counts


def declared_locals(binary):
    """Count local declarations only. Parameters live in type entries."""
    return {index: metrics["locals"] for index, metrics in wasm_body_metrics(binary).items()}


def allocation_counts(fixture):
    """Run a trusted main once with empty stdin, including all its callees."""
    from crank_lang.tooling.alloc_profile import profile_native
    try:
        with tempfile.TemporaryDirectory() as folder:
            report = profile_native(fixture, folder, timeout=30, require_success=True)
    except subprocess.SubprocessError as error:
        raise BudgetError(f"allocation workload failed: {error}") from error
    return {"allocs": report["totals"]["allocations"],
            **{name + "_allocs": row["allocations"] for name, row in report["domains"].items()}}


def fixture_budgets(fixture):
    """Read directives without compiling or executing any fixture."""
    try:
        return parse_budgets(fixture.read_text(encoding="utf-8"))
    except (BudgetError, UnicodeError) as error:
        raise BudgetError(prefixed(fixture, error)) from error


def fixture_warnings(fixture, budgets):
    """Describe unmeasured targets without compiling or executing the fixture."""
    source = Path(fixture).read_text(encoding="utf-8")
    return [f"{fixture}: line {line}: warning: {text}" for line, text in directive_warnings(source, budgets)]


def check_fixture(fixture):
    """Measure every backend, then raise one error listing each failed target."""
    fixture = Path(fixture).resolve()
    budgets = fixture_budgets(fixture)
    results, problems = [], []
    for backend in dict.fromkeys(budget.backend for budget in budgets):
        try:
            target, _ = BACKENDS[backend]
            _, checker, diagnostics, _ = compile_path(fixture, target=target)
            if diagnostics:
                raise BudgetError(f"fixture failed to compile: {diagnostics[0].code} {diagnostics[0].message}")
            emitter = NativeBounds(checker) if backend == "native" else DirectWasmBackend(checker, profile=PROFILE)
            selected, unresolved = {}, []
            for budget in budgets:
                if budget.backend != backend:
                    continue
                try:
                    selected[budget] = resolve_function(emitter.ir.functions, fixture, budget.function)
                except BudgetError as error:
                    unresolved.append(f"line {budget.line}: {error}")
            if unresolved:
                raise BudgetError("\n".join(unresolved))
            artifact, _ = emitter.generate()
            if backend == "native":
                counts = {name: {"bounds": n} for name, n in emitter.counts.items()}
                if any(budget.metric in ALLOCATION_METRICS for budget in selected):
                    counts.setdefault("main", {}).update(allocation_counts(fixture))
            else:
                slots = wasm_body_metrics(artifact)
                counts = {name: slots[index] for name, index in emitter.functions.items() if index in slots}
            missing = [f"line {budget.line}: no {budget.metric} metric for emitted function {budget.function}"
                       for budget, name in selected.items() if budget.metric not in counts.get(name, {})]
            if missing:
                raise BudgetError("\n".join(missing))
            for budget, name in selected.items():
                actual = counts[name][budget.metric]
                passed = actual == budget.limit if budget.comparison == "==" else actual <= budget.limit
                results.append(dict(asdict(budget), profile=PROFILE, target=target,
                                    specialization=name, actual=actual, passed=passed))
        except (Fault, ValueError, NotImplementedError) as error:
            problems.append(prefixed(f"{fixture}: {backend} ({PROFILE}, {target})", error))
    if problems:
        raise BudgetError("\n".join(problems))
    return sorted(results, key=lambda row: row["line"])


def collect(fixtures, read, errors):
    """Apply read to every fixture, keeping each failure instead of stopping."""
    found = []
    for fixture in fixtures:
        try:
            found.append((fixture, read(fixture)))
        except (OSError, BudgetError) as error:
            errors.append(str(error))
    return found


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", action="store_true", help="List directives without compiling or running fixtures. "
                        "Defaults to the compiler suite's codegen-budgets folder.")
    parser.add_argument("fixtures", type=Path, nargs="*")
    args = parser.parse_args(argv)
    if not args.fixtures and not args.list:
        parser.error("measurement requires explicit fixture paths")
    errors = []
    if args.list:
        folder = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "codegen-budgets"
        fixtures = args.fixtures or sorted(folder.glob("*.crk"))
        if not fixtures:
            errors.append(f"No budget fixtures found in {folder}")
        inventory = collect(fixtures, fixture_budgets, errors)
        warnings = [] if errors else collect(inventory, lambda entry: fixture_warnings(*entry), errors)
        if errors:
            print("\n".join(errors), file=sys.stderr)
            return 2
        for _, lines in warnings:
            for line in lines:
                print(line, file=sys.stderr)
        print(json.dumps([dict(asdict(budget), fixture=str(path)) for path, budgets in inventory
                          for budget in budgets], indent=2))
        return 0
    # Reject every bad directive in the collection before any build or run.
    collect(args.fixtures, lambda fixture: fixture_budgets(Path(fixture).resolve()), errors)
    measured = [] if errors else collect(args.fixtures, check_fixture, errors)
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 2
    results = [dict(result, fixture=str(fixture)) for fixture, rows in measured for result in rows]
    print(json.dumps(results, indent=2))
    return int(any(not row["passed"] for row in results))


if __name__ == "__main__":
    raise SystemExit(main())
