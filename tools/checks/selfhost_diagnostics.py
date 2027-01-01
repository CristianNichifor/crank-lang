"""Compare the prototype token stream and first parser diagnostic against Python.

Run from the repository root with the prebuilt lexer and parser drivers. The
default corpus pins each rejection to its expected diagnostic. The optional survey
also reports gaps in the remaining top-level rejection fixtures. Programs
rejected only during type checking or lowering are outside this comparison.
"""
import argparse
import json
from pathlib import Path

from crank_lang.frontend.frontend import Parser
from tools.checks.selfhost_inventory import inventory


REJECT = Path("tests/reject")
# The interpreter smoke test takes the first case per code. Native CI checks every entry.
CASES = {
    "byte-literal-non-ascii": "E001",
    "byte-literal-empty": "E001",
    "byte-literal-escape": "E001",
    "byte-literal-escape-one-digit": "E001",
    "byte-literal-two-characters": "E001",
    "number-binary-digit": "E001",
    "number-hex-digit": "E001",
    "number-hex-empty": "E001",
    "number-hex-separator": "E001",
    "string-escape-cut-character": "E001",
    "string-escape-not-utf8": "E001",
    "string-escape-one-digit": "E001",
    "number-other-digits-after": "E001",
    "number-other-digits-exponent": "E001",
    "number-other-digits-fraction": "E001",
    "number-other-digits": "E001",
    "array-repeat-two-values": "E002",
    "array-repeat-variable-name": "E002",
    "closure-short-mixed": "E002",
    "destructure-annotation": "E002",
    "destructure-mut-pattern": "E002",
    "destructure-nested": "E002",
    "destructure-underscore": "E002",
    "fail-after-return": "E002",
    "fail-reserved-word": "E002",
    "fail-statement-no-value": "E002",
    "match-text-as-value": "E002",
    "match-text-guard": "E002",
    "range-loop-inclusive-mut-index": "E002",
    "range-loop-mut-index": "E002",
    "typed-error-reserved-word": "E002",
    "constant-type-named-array": "E102",
    "catch-leave-name-as-label": "E109",
    "labelled-loop-not-loop": "E114",
    "closure-in-buffer-element": "E130",
    "comptime-coefficient-limit": "E180",
    "comptime-division": "E180",
    "comptime-nonlinear": "E180",
    "match-several-variants-other-enum": "E190",
    "match-shared-nested": "E190",
    "variant-fields-declare-empty": "E190",
    "variant-fields-declare-private": "E206",
    "c-variadic": "E210",
    "distinct-equal-from-fields": "E220",
    "trait-generic-impl-head": "E220",
    "traits-derived-describe-trait": "E220",
    "traits-from-fields-not-derivable": "E220",
    "trait-receiver-mode-mismatch": "E221",
    "trait-signature-mismatch": "E221",
    "trait-default-missing-required": "E222",
    "trait-extra-method": "E222",
    "trait-missing-method": "E222",
    "trait-conflicting-impls": "E226",
    "trait-generic-impl-conflict": "E226",
    "traits-derived-order-duplicate": "E226",
    "closure-env-pointer-type": "E236",
    "traits-derived-generic-equal-concrete": "E237",
    "traits-derived-mixed-fields": "E237",
    "traits-from-fields-field-without-equal": "E237",
    "traits-from-fields-variant-without-equal": "E237",
    "time-unknown-type": "E309",
    "typed-error-no-variants": "E310",
    "typed-error-duplicate-message": "E310",
    "typed-error-payload-variant": "E310",
    "catch-binding-in-while": "E314",
    "catch-binding-not-first": "E314",
    "catch-block-empty-not-first": "E314",
    "catch-block-not-first": "E314",
    "catch-leave-in-while": "E314",
    "catch-leave-not-first": "E314",
    "range-loop-catch-end": "E314",
    "error-without-enum": "E316",
    "field-alignment-not-power": "E350",
    "field-alignment-context": "E350",
    "field-alignment-too-large": "E350",
    "distinct-list-base-mut": "E403",
    "distinct-list-not-exported": "E403",
    "match-text-wildcard-first": "E700",
    "match-shared-wildcard": "E700",
    "match-text-wildcard-listed": "E700",
    "match-wildcard-duplicate": "E700",
    "match-wildcard-not-last": "E700",
    "match-text-range": "E701",
    "match-text-after-number": "E701",
    "match-text-after-variant": "E701",
    "match-text-constant": "E701",
    "match-text-then-number": "E701",
    "match-text-then-variant": "E701",
    "variant-fields-nested": "E703",
    "match-text-borrow": "E704",
    "const-call-initialiser": "E705",
    "const-negated-text": "E705",
    "const-table-scalar": "E705",
    "const-below-lowest": "E706",
    "const-divide-by-zero": "E706",
    "const-negated-lowest": "E706",
    "const-overflow": "E706",
    "small-integer-constant": "E706",
    "const-cycle": "E707",
    "const-capability-type": "E708",
    "const-reads-refused-type": "E708",
    "token-cancel-constant": "E708",
    "token-clock-constant-array": "E708",
    "token-clock-constant": "E708",
    "token-executor-constant": "E708",
    "type-alias-cycle": "E709",
    "test-trap-unknown": "E717",
    "test-trap-interpreter-limit": "E717",
    "test-trap-missing": "E717",
    "destructure-duplicate-field": "E753",
    "variant-fields-field-twice": "E753",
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


def remaining_report(lexer, parser):
    """Check only unpinned rejects in CI, keeping the pinned report separate."""
    remaining = (path for path in paths(True) if path.stem not in CASES)
    report = inventory(remaining, lexer, parser, allow_empty=True)
    report["diagnostic_errors"] = list(errors(report))
    return report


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
