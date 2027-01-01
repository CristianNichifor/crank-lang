"""Compare the prototype token stream and first parser diagnostic against Python.

Run from the repository root with the prebuilt lexer and parser drivers. The
default corpus has one rejection per pinned diagnostic. The optional survey
also reports gaps in the remaining top-level rejection fixtures. Programs
rejected only during type checking or lowering are outside this comparison.
"""
import argparse
import json
from pathlib import Path

from crank_lang.frontend.frontend import Parser
from tools.checks.selfhost_inventory import inventory


REJECT = Path("tests/reject")
CASES = {
    "byte-literal-non-ascii": "E001",
    "array-repeat-two-values": "E002",
    "typed-error-no-variants": "E310",
    "error-without-enum": "E316",
    "field-alignment-not-power": "E350",
    "distinct-list-base-mut": "E403",
    "match-text-wildcard-first": "E700",
    "match-text-range": "E701",
    "match-text-borrow": "E704",
    "test-trap-unknown": "E717",
    "destructure-duplicate-field": "E753",
}


def paths(survey):
    for name in CASES:
        yield REJECT / f"{name}.crk"
    if survey:
        for path in sorted(REJECT.glob("*.crk")):
            if path.stem in CASES:
                continue
            # Keep CRLF intact for byte positions. Only Python decides which
            # additional sources are malformed before semantic checking.
            parser = Parser(path.read_bytes().decode("utf-8"))
            parser.program()
            if parser.diagnostics:
                yield path


def errors(report):
    """Limits, unsupported syntax and successful parses never count as rejections."""
    for row in report["files"]:
        path = row["path"]
        lexer, parser = row["lexer"], row["parser"]
        if lexer["status"] != "match":
            yield f"{path}: expected lexer match, got {lexer['status']}"
        if parser["status"] != "diagnostic_match":
            yield f"{path}: expected diagnostic_match, got {parser['status']}"
        else:
            expected = CASES.get(Path(path).stem)
            if expected and parser["python"]["code"] != expected:
                yield f"{path}: expected {expected}, got {parser['python']['code']}"


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--lexer", required=True, type=Path, help="prebuilt selfhost/driver.crk executable")
    cli.add_argument("--parser", required=True, type=Path, help="prebuilt selfhost/parser-driver.crk executable")
    cli.add_argument("--survey", action="store_true", help="include all Python parser rejects and fail on any gap")
    args = cli.parse_args(argv)
    try:
        report = inventory(paths(args.survey), args.lexer.resolve(strict=True), args.parser.resolve(strict=True))
    except (OSError, ValueError) as error:
        cli.error(str(error))
    report["survey"] = args.survey
    report["diagnostic_errors"] = list(errors(report))
    print(json.dumps(report, sort_keys=True, indent=2))
    return int(bool(report["diagnostic_errors"]))


if __name__ == "__main__":
    raise SystemExit(main())
