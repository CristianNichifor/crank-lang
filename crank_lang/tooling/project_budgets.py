"""Opt-in project limits for a successful crank check."""
from crank_lang.frontend.frontend import Parser
from crank_lang.frontend.modules import PROJECT_COLLECTION, source_libraries
from crank_lang.tooling.bounds_report import _shown


class _Spans(Parser):
    """Observe source declarations before expansion drops or clones them."""

    def decl(self):
        start = self.t
        node = super().decl()
        # pub and export recurse into decl. Only count the inner declaration.
        end = self.tokens[self.pos - 1]
        if node.kind == "fn" and start is node.token and end.text == "}":
            self.functions.append((node.value, start.line, end.line - start.line + 1))
        return node

    def stmt(self):
        node = super().stmt()
        if node.kind == "unsafe": self.unsafe += 1
        return node

    def measure(self):
        self.functions, self.unsafe = [], 0
        try:
            self.program()
        except RecursionError:
            raise ValueError(f"source nesting exceeds the budget parser limit in {self.t.file}") from None
        if self.diagnostics:
            raise ValueError(f"cannot measure budgets in {self.t.file}: {self.diagnostics[0].message}")
        return self.functions, self.unsafe


def _retained(checker, files):
    """Use crank bounds' single-site rule, even for multiple generic instances."""
    from crank_lang.backends.c.backend import CBackend
    from crank_lang.tooling.bounds_report import _sites
    previous = checker.include_tests
    checker.include_tests = False
    try:
        kept, _, _ = _sites(CBackend(checker))
    finally:
        checker.include_tests = previous
    return sum(file in files for file, _, _ in kept)


def apply_budgets(entry, checker, sources, result, *, as_json=False, target=None, multi_target=False):
    """Attach measurements to a completed check and fail it on any excess."""
    from crank_lang.frontend.budgets import load_budgets
    limits = load_budgets(entry)
    if not limits:
        raise ValueError("--budgets requires at least one limit in [budgets] in crank.toml")
    skipped = {}
    if "max-retained-checks" in limits and target == "wasm":
        if not multi_target:
            raise ValueError("max-retained-checks requires a native check, use --target native")
        skipped["max-retained-checks"] = "measured on native only"

    libraries = source_libraries(checker)
    files = sorted(file for file in sources if libraries.owner(file) == PROJECT_COLLECTION)
    observed = {key: 0 for key in sorted(limits) if key not in skipped}
    violations = []

    def record(key, value, **place):
        if key not in observed: return
        observed[key] = max(observed[key], value)
        if value > limits[key]:
            violations.append(dict(key=key, actual=value, limit=limits[key], **place))

    unsafe = 0
    for file in files:
        source = sources[file]
        if "max-file-lines" in limits:
            lines = source.count("\n") + int(bool(source) and not source.endswith("\n"))
            record("max-file-lines", lines, file=_shown(file))
        if "max-function-lines" in limits or "max-unsafe-blocks" in limits:
            functions, blocks = _Spans(source, file=file, _lossless=False).measure()
            unsafe += blocks
            for name, line, length in functions:
                record("max-function-lines", length, file=_shown(file), line=line, function=name)
    record("max-unsafe-blocks", unsafe)
    if "max-retained-checks" in observed:
        record("max-retained-checks", _retained(checker, set(files)))

    result["budgets"] = dict(limits=limits, observed=observed, skipped=skipped, violations=violations)
    prefix = f"{target} " if multi_target else ""
    if not as_json:
        for key, value in observed.items():
            result["output"].append(f"{prefix}{key}: {value} (limit {limits[key]})")
        for key, reason in skipped.items():
            result["output"].append(f"{prefix}{key}: {reason}")
    for issue in violations:
        where = issue.get("file", "")
        if "line" in issue: where += f":{issue['line']} ({issue['function']})"
        result["diagnostics"].append(
            f"{where + ': ' if where else ''}{prefix}{issue['key']} exceeded: {issue['actual']} > {issue['limit']}")
    if violations:
        result["ok"] = False
