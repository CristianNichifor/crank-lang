"""Compare a prebuilt bounded Crank checker with Python's local binding and type facts."""
import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import re

from crank_lang.frontend.frontend import Checker, Parser, construct_units
from tools.checks.selfhost_inventory import compare as run_driver
from tools.checks.selfhost_trees import ByteSpans


ROOT = Path(__file__).resolve().parents[2]


class _Names:
    """Observe the reference checker's actual resolution, including inferred let types."""

    def __init__(self, spans):
        self.spans = spans
        self.uses = []

    def reference(self, token, name, declaration, ty):
        if declaration is not None and declaration.kind in {"param", "bind"}:
            self.uses.append(dict(use=self.spans(token)[:2], declaration=self.spans(declaration.token)[:2],
                                  type=str(ty)))

    def declared(self, program): pass
    def bodies(self): pass
    def definition(self, token, name, ty): pass
    def annotation(self, token, name, declarations): pass
    def return_annotation(self, token, name, declarations): pass


def reference(source):
    """Run the standalone frontend for the single-file, import-free comparison corpus."""
    parser = Parser(source)
    program = parser.program()
    names = _Names(ByteSpans(source))
    diagnostics = parser.diagnostics
    if not diagnostics:
        construct_units(program)
        checker = Checker(program)
        checker.index_sink = names
        diagnostics = checker.check()
    if diagnostics:
        first = diagnostics[0]
        return dict(code=first.code, span=names.spans(first.token)[:2])
    return dict(uses=names.uses)


def _number(text):
    if not text.isdecimal():
        raise ValueError("expected an unsigned decimal")
    return int(text)


def _reply(output):
    lines = output.decode("ascii").splitlines()
    if not lines:
        raise ValueError("empty checker reply")
    head = lines[0].split()
    if len(lines) == 1:
        if len(head) == 3 and head[0] == "UNSUPPORTED":
            return dict(unsupported=list(map(_number, head[1:])))
        if len(head) == 4 and head[0] == "ERR" and re.fullmatch(r"E[0-9]{3}", head[1]):
            return dict(code=head[1], span=list(map(_number, head[2:])))
    if len(head) != 2 or head[0] != "OK" or _number(head[1]) != len(lines) - 1:
        raise ValueError("invalid checker header or use count")
    uses = []
    for line in lines[1:]:
        start, end, target, stop, ty = line.split()
        uses.append(dict(use=[_number(start), _number(end)], declaration=[_number(target), _number(stop)], type=ty))
    return dict(uses=uses)


def compare(source, output):
    expected = reference(source)
    try:
        worker = _reply(output)
    except ValueError as error:
        return dict(status="mismatch", python=expected, reason=str(error))
    status = "mismatch"
    if "unsupported" in worker and "uses" in expected:
        # Only valid programs can pin the unsupported boundary. A refusal
        # must still point to a source token using UTF-8 byte coordinates.
        spans = ByteSpans(source)
        if any(spans(token)[:2] == worker["unsupported"] for token in Parser(source).tokens
               if token.start < token.end):
            status = "unsupported"
    elif worker == expected:
        status = "diagnostic_match" if "code" in expected else "match"
    return dict(status=status, python=expected, worker=worker)


def inventory(checker, cases):
    rows, errors = [], []
    for path, expected in sorted(cases.items()):
        data = (ROOT / path).read_bytes()
        source = data.decode("utf-8")
        result = run_driver(checker, data, lambda output: compare(source, output))
        status = result["status"]
        observed = result["python"]["code"] if status == "diagnostic_match" else status
        if observed != expected:
            errors.append(f"{path}: expected {expected}, got {observed}")
        rows.append(dict(path=path, expected=expected, sha256=hashlib.sha256(data).hexdigest(), **result))
    if not rows:
        raise ValueError("empty semantic corpus")
    return dict(format="crank.selfhost.semantics.v1", counts=Counter(row["status"] for row in rows),
                files=rows, errors=errors)


def main(argv=None):
    from tools.checks.selfhost_semantic_cases import CASES

    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--checker", required=True, type=Path, help="prebuilt semantic checker driver")
    args = cli.parse_args(argv)
    try:
        report = inventory(args.checker.resolve(strict=True), CASES)
    except (OSError, ValueError) as error:
        cli.error(str(error))
    print(json.dumps(report, indent=2, sort_keys=True))
    return int(bool(report["errors"]))


if __name__ == "__main__":
    raise SystemExit(main())
