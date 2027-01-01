"""Inventory two prebuilt selfhost drivers against Python, without compiling corpus files."""
import argparse
from collections import Counter
import hashlib
from itertools import zip_longest
import json
from pathlib import Path
import subprocess

from crank_lang.frontend.frontend import Parser
from tools.checks.selfhost_trees import _flat_tree, canonical_tree


KINDS = ("space", "comment", "nl", "number", "string", "id", "op", "bad", "eof")
LIMITS = dict(source_bytes=1 << 20, expression_depth=24, type_depth=24,
              nodes=65536, edges=65536, parameters=256, arguments=256, type_arguments=256)
FAILURES = {"mismatch", "driver_error", "comparison_error"}
FIXTURES = ("tests/fixtures/selfhost-parser-input.crk",
            "tests/fixtures/selfhost-parser-module.crk",
            "tests/fixtures/selfhost-parser-dotted.crk",
            "tests/fixtures/selfhost-parser-imports.crk",
            "tests/fixtures/selfhost-parser-records.crk",
            "tests/fixtures/selfhost-parser-control.crk",
            "tests/fixtures/selfhost-parser-errors.crk",
            "tests/fixtures/selfhost-parser-postfix.crk",
            "tests/fixtures/selfhost-parser-results.crk",
            "tests/fixtures/selfhost-parser-generics.crk",
            "tests/fixtures/selfhost-parser-exports.crk",
            "tests/fixtures/selfhost-parser-mutation.crk",
            "tests/fixtures/selfhost-parser-slices.crk",
            "tests/fixtures/selfhost-parser-try.crk",
            "tests/fixtures/selfhost-parser-casts.crk",
            "tests/fixtures/selfhost-parser-for.crk",
            "tests/fixtures/selfhost-parser-match.crk")
DRIVERS = ("selfhost/driver.crk", "selfhost/parser-driver.crk")
# Completed declarations after imports, then the blocked declaration and
# the first occurrence of a significant token sequence in that declaration.
PARTIAL = {
    "selfhost/lexer.crk": (["LexerError", "Token", "kind_code", "start", "end", "line", "col",
                            "digit", "ident_start", "ident_continue", "horizontal", "has",
                            "number_prefix", "hex_digit", "valid_byte"], "lex", ("fail",)),
    "selfhost/parser.crk": (["ParserError", "Node", "ParseResult", "State", "trivia",
                             "prepare", "current", "take", "spelling", "is_text", "is_keypolicy",
                             "is_unsupported_type_start", "is_comptime", "mark_error", "expect",
                             "identifier", "binding_type_code", "scalar_code"], "append_node", ("Node", "{")),
}


def span(token):
    return [token.start, token.end, token.line, token.col]


def first_gap_span(tokens, start, sequence):
    # The Node type argument and Node constructor share a spelling. The
    # diagnostic must identify the constructor, even with intervening trivia.
    for i, token in enumerate(tokens):
        if token.start >= start and token.text == sequence[0]:
            if tuple(t.text for t in tokens[i:i + len(sequence)]) == sequence:
                return span(token)
    return None


def lexer_result(tokens, output):
    for index, (token, line) in enumerate(zip_longest(tokens, output.splitlines())):
        expected = [KINDS.index(token.kind), *span(token)] if token else None
        actual = list(map(int, line.split())) if line is not None else None
        if actual != expected:
            return dict(status="mismatch", index=index, expected=expected, actual=actual)
    return dict(status="match", tokens=len(tokens))


def parser_result(parser, output):
    # Preserve declaration starts before the frontend folds visibility modifiers,
    # aliases and constants into the canonical tree.
    items = dict(declarations=[], constants={}, aliases={})
    root = parser.program(item_docs=items)
    tokens = parser.lossless
    diagnostic = parser.diagnostics[0] if parser.diagnostics else None
    reference = dict(code=diagnostic.code, span=span(diagnostic.token)) if diagnostic else None
    tree, error = _flat_tree(parser.source, output, tokens=tokens)
    if error is None:
        if diagnostic:
            return dict(status="mismatch", python=reference, worker="accepted")
        try:
            equal = tree == canonical_tree(root)
        except (KeyError, AssertionError):
            return dict(status="mismatch", reason="worker accepted outside canonical subset")
        return dict(status="match") if equal else dict(status="mismatch", reason="AST")

    code, index, *position = error
    index = int(index)
    position = list(map(int, position))
    if (len(output.splitlines()) != 1 or not 0 <= index < len(tokens)
            or position != span(tokens[index])):
        return dict(status="mismatch", reason="diagnostic token/span", code=code, index=index,
                    span=position, python=reference)
    status = {"E900": "unsupported", "E003": "depth_limit", "E004": "storage_or_list_limit"}.get(code)
    worker = dict(code=code, span=position)
    if status is None:
        status = "diagnostic_match" if reference == worker else "mismatch"
    result = dict(status=status, worker=worker, python=reference, token=tokens[index].text[:48])
    if status == "unsupported":
        declarations = items["declarations"]
        result["declaration_index"] = next((i for i, (start, _, _) in enumerate(declarations)
                                            if start == tokens[index]), None)
        imports = 0
        if declarations and declarations[0][1] == "module":
            for _, kind, _ in declarations[1:]:
                if kind != "import":
                    break
                imports += 1
        result["header_imports"] = imports
        if not reference and imports:
            # E900 can now point inside a declaration (a field type or return
            # type). Never count that declaration as part of the parsed prefix.
            blocked = next((i for i in reversed(range(len(declarations)))
                            if declarations[i][0].start <= position[0]), None)
            if blocked is not None and blocked > imports:
                start, _, name = declarations[blocked]
                result["blocked"] = dict(name=name, start=start.start, index=blocked,
                                         after_imports=[d[2] for d in declarations[imports + 1:blocked]],
                                         repeated=any(start.start <= t.start < position[0]
                                                      and t.text == tokens[index].text for t in parser.tokens))
    return result


def compare(executable, data, check):
    try:
        run = subprocess.run([executable], input=data, capture_output=True, timeout=30, check=True)
    except subprocess.CalledProcessError as error:
        return dict(status="driver_error", exit_code=error.returncode)
    except (OSError, subprocess.TimeoutExpired) as error:
        return dict(status="driver_error", reason=type(error).__name__)
    try:
        return check(run.stdout)
    except (AssertionError, KeyError, IndexError, ValueError, RecursionError) as error:
        return dict(status="comparison_error", reason=type(error).__name__)


def inspect(path, lexer, parser, *, baseline=False):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        data = stream.read(LIMITS["source_bytes"] + 1)
        digest.update(data)
        for block in iter(lambda: stream.read(65536), b""):
            digest.update(block)
        size = stream.tell()
    row = dict(path=path.as_posix(), bytes=size, sha256=digest.hexdigest())
    if size > LIMITS["source_bytes"] or not data.isascii():
        reason = "source_limit" if size > LIMITS["source_bytes"] else "non_ascii"
        return dict(row, lexer=dict(status=reason), parser=dict(status=reason))
    python = Parser(data.decode("ascii"))
    row["lexer"] = compare(lexer, data, lambda out: lexer_result(python.lossless, out))
    result = row["parser"] = compare(parser, data, lambda out: parser_result(python, out))
    if baseline and row["path"] in PARTIAL and "blocked" in result:
        # A later diagnostic alone cannot prove that the preceding AST was
        # preserved. Compare that complete prefix independently of the full file.
        blocked = result["blocked"]
        sequence = PARTIAL[row["path"]][2]
        row["expected_gap_span"] = first_gap_span(python.tokens, blocked["start"], sequence)
        prefix = data[:blocked["start"]]
        check = compare(parser, prefix, lambda out: parser_result(Parser(prefix.decode("ascii")), out))
        # Credit only declarations with a matching AST, excluding module/import
        # lines so adding a dependency cannot inflate the progress measure.
        verified = len(blocked["after_imports"]) if check["status"] == "match" else 0
        row["prefix"] = dict(bytes=len(prefix), declarations=blocked["index"],
                             verified_after_imports=verified, parser=check)
    return row


def inventory(paths, lexer, parser, *, baseline=False):
    files = set()
    for path in paths:
        if path.is_dir():
            files.update(p for p in path.rglob("*.crk") if p.is_file())
        else:
            files.add(path)
    if not files:
        raise ValueError("empty corpus")
    rows = [inspect(path, lexer, parser, baseline=baseline) for path in sorted(files)]
    identity = [[row["path"], row["sha256"]] for row in rows]
    digest = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
    counts = {stage: Counter(row[stage]["status"] for row in rows) for stage in ("lexer", "parser")}
    unsupported = Counter(row["parser"]["token"] for row in rows if row["parser"]["status"] == "unsupported")
    return dict(format="crank.selfhost.inventory.v1", corpus_sha256=digest,
                limits=LIMITS, counts=counts, unsupported_tokens=unsupported, files=rows)


def baseline_errors(report):
    """Keep the supported fixtures and the first gap in each prototype explicit."""
    rows = {row["path"]: row for row in report["files"]}
    for path in (*FIXTURES, *DRIVERS, *PARTIAL):
        if path not in rows:
            yield f"{path}: missing from inventory"
            continue
        row = rows[path]
        if row["lexer"]["status"] != "match":
            yield f"{path}: expected lexer match, got {row['lexer']['status']}"
        result = row["parser"]
        if path not in PARTIAL:
            if result["status"] != "match":
                yield f"{path}: expected parser match, got {result['status']}"
            continue
        completed, name, sequence = PARTIAL[path]
        blocked = result.get("blocked")
        if (result["status"] != "unsupported" or not blocked or blocked["after_imports"] != completed
                or blocked["name"] != name or result["worker"]["span"] != row["expected_gap_span"]):
            yield f"{path}: expected first {' '.join(sequence)} in {name} after {completed}, got {result}"
        elif row["prefix"]["parser"]["status"] != "match":
            yield f"{path}: expected preceding declarations to match, got {row['prefix']}"


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--lexer", required=True, type=Path, help="prebuilt selfhost/driver.crk executable")
    cli.add_argument("--parser", required=True, type=Path, help="prebuilt selfhost/parser-driver.crk executable")
    cli.add_argument("--baseline", action="store_true", help="check the hosted corpus from repository root")
    cli.add_argument("paths", type=Path, nargs="*", help="source files or recursive .crk directories")
    args = cli.parse_args(argv)
    if args.baseline == bool(args.paths):
        cli.error("specify either --baseline or one or more paths")
    paths = [*map(Path, FIXTURES), Path("selfhost")] if args.baseline else args.paths
    try:
        report = inventory(paths, args.lexer.resolve(strict=True), args.parser.resolve(strict=True),
                           baseline=args.baseline)
    except (OSError, ValueError) as error:
        cli.error(str(error))
    if args.baseline:
        report["baseline_errors"] = list(baseline_errors(report))
    print(json.dumps(report, sort_keys=True, indent=2))
    failed = any(FAILURES.intersection(counts) for counts in report["counts"].values())
    return int(failed or bool(report.get("baseline_errors")))


if __name__ == "__main__":
    raise SystemExit(main())
