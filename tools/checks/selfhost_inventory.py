"""Inventory two prebuilt selfhost drivers against Python, without compiling corpus files."""
import argparse
from collections import Counter
import hashlib
from itertools import zip_longest
import json
from pathlib import Path
import subprocess

from tools.checks.selfhost_trees import ByteSpans, SourceParser, _flat_tree, canonical_tree


KINDS = ("space", "comment", "nl", "number", "string", "id", "op", "bad", "eof")
LIMITS = dict(source_bytes=1 << 20, expression_depth=24, type_depth=24,
              nodes=65536, edges=65536, parameters=256, arguments=256, type_arguments=256, type_parameters=256,
              array_length_nodes=128, array_length_symbols=32, where_constraints=32,
              traits_per_bound=32, closure_captures=256, supertraits=32, trait_items=256)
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
            "tests/fixtures/selfhost-parser-match.crk",
            "tests/fixtures/selfhost-parser-fail.crk",
            "tests/fixtures/selfhost-parser-construct.crk",
            "tests/fixtures/selfhost-parser-recovery.crk",
            "tests/fixtures/selfhost-parser-arrays.crk",
            "tests/fixtures/selfhost-parser-variants.crk")
PROTOTYPES = ("selfhost/driver.crk", "selfhost/parser-driver.crk", "selfhost/checker-driver.crk",
              "selfhost/lexer.crk", "selfhost/parser.crk", "selfhost/checker.crk",
              "selfhost/project-driver.crk", "selfhost/project.crk", "selfhost/project_file.crk")
# Pin both tiers so removing a dependency never silently reduces syntax coverage.
DIRECT_IMPORTS = ("core/mem.crk", "core/owned_list.crk", "core/io.crk", "core/json.crk",
                  "core/host.crk", "core/map.crk", "core/utf8.crk")
INDIRECT_IMPORTS = ("base/cleanup.crk", "base/iter.crk", "base/task.crk", "core/file_read.crk",
                    "core/format_digits.crk", "core/index_error.crk", "core/key_error.crk",
                    "core/missing_key_error.crk", "core/option.crk", "core/room_error.crk",
                    "core/text.crk")
TOP_LEVEL_EXAMPLES = tuple(f"examples/{name}.crk" for name in (
    "arena-buffers", "arena-byte-builder", "borrowed-lookup", "borrowed-visitor", "bounded-memory",
    "buffers", "byte-builder-join", "closures", "closures-escaping", "closures-escaping-callbacks",
    "closures-escaping-dispatch", "closures-escaping-exhausted", "closures-escaping-fields",
    "closures-escaping-move", "closures-escaping-nested", "closures-escaping-owned-callbacks",
    "closures-escaping-views", "closures-values", "comptime", "config-arena-report", "config-location",
    "core-float", "direct-aggregates", "direct-capabilities", "direct-errors", "direct-ownership",
    "direct-scalar", "enums", "error-context", "errors", "expression-evaluator", "fallible-views",
    "format-float", "format-float32", "freestanding-kernel", "freestanding-mix-checksum",
    "function-values", "generational-pool", "generic-data", "generic-functions", "identifier-intern",
    "indexed-collections", "json-lines", "json-lines-stream", "kernel-allocator-hook",
    "kernel-arena-reuse", "kernel-mmio-register", "map-words", "numeric", "owned-packet-report",
    "owning-buffer", "owning-buffer-growth", "owning-key-policies", "owning-rows", "owning-slices",
    "packet-report", "readonly-views", "record-buffer", "record-destructure", "scoped-alias",
    "semantics", "set-words", "storage-collections", "telemetry", "text-validate", "utf8-count",
    "utf8-echo", "views", "word-count",
))
COMPILER_WORKLOAD = tuple(f"examples/compiler-workload/{name}.crk" for name in (
    "evaluator", "lexer", "main", "parser",
))
TYPE_CHECKER = tuple(f"applications/type_checker/{name}.crk" for name in (
    "checker/bundle", "checker/check", "checker/context", "checker/declare", "checker/exhaust",
    "checker/ids", "checker/infer", "checker/lexer", "checker/lookup", "checker/modules",
    "checker/parser", "checker/problems", "checker/report", "checker/resolve", "checker/scopes",
    "checker/source", "checker/tokens", "checker/tree", "checker/types", "checks", "main", "options",
))
EXAMPLES = (*TOP_LEVEL_EXAMPLES, *DIRECT_IMPORTS, *INDIRECT_IMPORTS, *COMPILER_WORKLOAD, *TYPE_CHECKER,
            "core/number.crk", "core/io_source.crk", "core/io_sink.crk", "core/watch.crk",
            "core/fixed_buffers.crk", "core/search.crk", "core/sync.crk", "core/path.crk",
            "tests/pass/generic-data-bounds.crk", "tests/pass/trait-call-on-ref.crk",
            "tests/pass/traits-concrete-associated.crk", "tests/pass/catch-owned-values.crk",
            "tests/pass/task-error-void.crk",
            "tests/pass/const-alias.crk",
            "tests/pass/text-str-bytes.crk", "tests/pass/str-bytes-view.crk",
            "tests/pass/byte-escapes.crk", "tests/pass/string-literal-bytes.crk",
            "tests/pass/path.crk", "tests/pass/grapheme.crk", "tests/pass/unicode.crk",
            "tests/pass/config-detail.crk", "tests/pass/checker-tagged-ids.crk",
            "tests/pass/distinct-generic.crk", "tests/pass/new-value-before-mut.crk",
            "tests/pass/distinct-types/ids.crk", "tests/pass/distinct-types/main.crk",
            "tests/pass/field-alignment.crk", "tests/pass/field-alignment-heap.crk",
            "tests/pass/key-policy.crk",
            "tests/pass/key-policy-qualified.crk", "tests/pass/map-set-owning.crk",
            "tests/pass/module-errors.crk")


def span(token):
    return [token.start, token.end, token.line, token.col]


def lexer_result(tokens, output, *, spans=span):
    for index, (token, line) in enumerate(zip_longest(tokens, output.splitlines())):
        expected = [KINDS.index(token.kind), *spans(token)] if token else None
        actual = list(map(int, line.split())) if line is not None else None
        if actual != expected:
            return dict(status="mismatch", index=index, expected=expected, actual=actual)
    return dict(status="match", tokens=len(tokens))


def parser_result(parser, output, *, spans=None):
    if spans is None:
        spans = ByteSpans(parser.source)
    # Preserve declaration starts before the frontend folds visibility modifiers,
    # aliases and constants into the canonical tree.
    items = dict(declarations=[], constants={}, aliases={})
    root = parser.program(item_docs=items)
    tokens = parser.lossless
    diagnostic = parser.diagnostics[0] if parser.diagnostics else None
    reference = dict(code=diagnostic.code, span=spans(diagnostic.token)) if diagnostic else None
    tree, error = _flat_tree(parser.source, output, tokens=tokens, spans=spans)
    if error is None:
        if diagnostic:
            return dict(status="mismatch", python=reference, worker="accepted")
        try:
            equal = tree == canonical_tree(root, spans=spans)
        except (KeyError, AssertionError):
            return dict(status="mismatch", reason="worker accepted outside canonical subset")
        if not equal:
            return dict(status="mismatch", reason="AST")
        # _flat_tree checked both header counts against the emitted records.
        nodes, edges = map(int, output.partition(b"\n")[0].split()[2:])
        if nodes > LIMITS["nodes"] or edges > LIMITS["edges"]:
            return dict(status="mismatch", reason="parser exceeded arena limits")
        verified = sum(kind not in {"module", "import"} for _, kind, _ in items["declarations"])
        return dict(status="match", nodes=nodes, edges=edges, verified_after_imports=verified)

    code, index, *position = error
    index = int(index)
    position = list(map(int, position))
    if (len(output.splitlines()) != 1 or not 0 <= index < len(tokens)
            or position != spans(tokens[index])):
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
                            if declarations[i][0].start <= tokens[index].start), None)
            if blocked is not None and blocked > imports:
                start, _, name = declarations[blocked]
                result["blocked"] = dict(name=name, start=spans(start)[0], index=blocked,
                                         after_imports=[d[2] for d in declarations[imports + 1:blocked]],
                                         repeated=any(start.start <= t.start < tokens[index].start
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


def supported_spelling(token):
    # Bad tokens include a single Unicode scalar or a closed bad byte
    # literal. Python alone absorbs Unicode word characters after 0x/0b.
    return token.text.isascii() or token.kind in {"comment", "string", "bad"}


def inspect(path, lexer, parser):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        data = stream.read(LIMITS["source_bytes"] + 1)
        digest.update(data)
        for block in iter(lambda: stream.read(65536), b""):
            digest.update(block)
        size = stream.tell()
    row = dict(path=path.as_posix(), bytes=size, sha256=digest.hexdigest())

    def excluded(reason):
        return dict(row, lexer=dict(status=reason), parser=dict(status=reason))

    if size > LIMITS["source_bytes"]:
        return excluded("source_limit")
    try:
        source = data.decode("utf-8")
    except UnicodeDecodeError:
        return excluded("invalid_utf8")
    python = SourceParser(source)
    if not source.isascii() and not all(map(supported_spelling, python.lossless)):
        return excluded("non_ascii")
    spans = ByteSpans(source)
    row["lexer"] = compare(lexer, data, lambda out: lexer_result(python.lossless, out, spans=spans))
    row["parser"] = compare(parser, data, lambda out: parser_result(python, out, spans=spans))
    return row


def inventory(paths, lexer, parser, *, allow_empty=False):
    files = set()
    for path in paths:
        if path.is_dir():
            files.update(p for p in path.rglob("*.crk") if p.is_file())
        else:
            files.add(path)
    if not files and not allow_empty:
        raise ValueError("empty corpus")
    rows = [inspect(path, lexer, parser) for path in sorted(files)]
    identity = [[row["path"], row["sha256"]] for row in rows]
    digest = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
    counts = {stage: Counter(row[stage]["status"] for row in rows) for stage in ("lexer", "parser")}
    unsupported = Counter(row["parser"]["token"] for row in rows if row["parser"]["status"] == "unsupported")
    return dict(format="crank.selfhost.inventory.v1", corpus_sha256=digest,
                limits=LIMITS, counts=counts, unsupported_tokens=unsupported, files=rows)


def baseline_errors(report):
    """Require complete token and tree matches for every hosted input."""
    for path in sorted(set(FIXTURES + PROTOTYPES + EXAMPLES) - {row["path"] for row in report["files"]}):
        yield f"{path}: missing from inventory"
    for row in report["files"]:
        for stage in ("lexer", "parser"):
            result = row[stage]
            if result["status"] != "match":
                yield f"{row['path']}: expected {stage} match, got {result}"


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--lexer", required=True, type=Path, help="prebuilt selfhost/driver.crk executable")
    cli.add_argument("--parser", required=True, type=Path, help="prebuilt selfhost/parser-driver.crk executable")
    cli.add_argument("--baseline", action="store_true", help="check the hosted corpus from repository root")
    cli.add_argument("paths", type=Path, nargs="*", help="source files or recursive .crk directories")
    args = cli.parse_args(argv)
    if args.baseline == bool(args.paths):
        cli.error("specify either --baseline or one or more paths")
    paths = [*map(Path, FIXTURES + EXAMPLES), Path("selfhost")] if args.baseline else args.paths
    try:
        report = inventory(paths, args.lexer.resolve(strict=True), args.parser.resolve(strict=True))
    except (OSError, ValueError) as error:
        cli.error(str(error))
    if args.baseline:
        report["baseline_errors"] = list(baseline_errors(report))
    print(json.dumps(report, sort_keys=True, indent=2))
    failed = any(FAILURES.intersection(counts) for counts in report["counts"].values())
    return int(failed or bool(report.get("baseline_errors")))


if __name__ == "__main__":
    raise SystemExit(main())
