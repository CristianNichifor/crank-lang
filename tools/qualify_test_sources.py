"""Rewrite inline Crank sources in tests/*.py to qualified imports and calls.

Python string literals (implicit concatenations joined) that contain a selective
core.* import go through fix_imports.rewrite_source; then every remaining
value.method(...) call is rewritten lexically to method(value, ...).
Usage: python3 tools/qualify_test_sources.py [--check] tests/*.py
"""
import ast
import io
import re
import sys
import tokenize
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from frontend import Parser  # noqa: E402
from fix_imports import rewrite_source, Refusal, _significant, _receiver_start  # noqa: E402
from modules import _COLLECTION_IMPORT  # noqa: E402

SKIP = {"test_fix_imports.py", "test_collection_deprecations.py"}
LEGACY = re.compile(r"import core\.[A-Za-z_.]+\.\{")
SOURCE_HINT = re.compile(r"\bfn\s+\w+\s*\(|\bimport\b")
PLACEHOLDER = str(ROOT / "tests" / "_inline_source.uni")


_CLOSERS = {")": "(", "]": "[", "}": "{"}


def receiver_start(tokens, index):
    """First token of the postfix expression ending at tokens[index], literals included."""
    token = tokens[index]
    if token.text != "}":
        return _receiver_start(tokens, index)
    depth = 0
    while index >= 0:
        if tokens[index].text == "}": depth += 1
        elif tokens[index].text == "{":
            depth -= 1
            if depth == 0: break
        index -= 1
    index -= 1  # the literal's type: Name, Name(args), pkg.Name or [N]T
    if index < 0: return None
    if tokens[index].text == ")":
        start = _receiver_start(tokens, index)
        return start
    if tokens[index].kind != "id": return None
    while index >= 2 and tokens[index - 1].text == "." and tokens[index - 2].kind == "id":
        index -= 2
    while index >= 1 and tokens[index - 1].text == "]":
        depth = 0
        while index >= 1:
            index -= 1
            if tokens[index].text == "]": depth += 1
            elif tokens[index].text == "[":
                depth -= 1
                if depth == 0: break
    if tokens[index - 1].text in {")", "]", "}"} or tokens[index - 1].kind == "id":
        return None  # a statement boundary we cannot see lexically
    return index


EXTRA_NAMESPACES = set()


def qualify_methods(source):
    """method(value, ...) for every value.method(...) outside namespaces and enums."""
    parser = Parser(source, file=PLACEHOLDER)
    program = parser.program()
    if parser.diagnostics:
        raise Refusal(f"does not parse ({parser.diagnostics[0].code})")
    tokens = _significant(parser.lossless)
    namespaces = set(EXTRA_NAMESPACES)
    for node in program.children:
        if node.kind != "import": continue
        match = _COLLECTION_IMPORT.fullmatch(node.value)
        if match:
            namespaces.add(match.group(3) or match.group(2).rsplit("/", 1)[-1])
    edits = []
    for index in range(2, len(tokens) - 1):
        token = tokens[index]
        if token.kind != "id" or tokens[index - 1].text != "." or tokens[index + 1].text != "(":
            continue
        start = receiver_start(tokens, index - 2)
        if start is None:
            continue
        head = tokens[start]
        if start == index - 2 and head.kind == "id" and (head.text in namespaces or head.text[:1].isupper()):
            continue  # namespace.function(...) or Enum.Variant(...)
        if start == index - 2 and head.kind in {"int", "number", "float"}:
            continue  # numeric literal receivers are rare and lexically ambiguous
        empty = tokens[index + 2].text == ")"
        edits.append((head.start, head.start, f"{token.text}(", -index))
        edits.append((tokens[index - 1].start, tokens[index + 1].end, "" if empty else ", ", 0))
    if not edits:
        return source
    edits.sort(key=lambda edit: (edit[0], edit[1] != edit[0], edit[3]))
    out, cursor = [], 0
    for start, end, text, _ in edits:
        if start < cursor: raise Refusal("overlapping rewrites")
        out.append(source[cursor:start]); out.append(text)
        cursor = end
    out.append(source[cursor:])
    rewritten = "".join(out)
    return qualify_methods(rewritten) if rewritten != source else rewritten


SCRATCH = Path(__import__("os").environ.get("QUALIFY_SCRATCH", "/tmp")) / "qualify_inline.uni"
NEGATIVE = re.compile(r"assertRaises|reject|[Ff]ault|diagnostic|E[0-9]{3}|error|fails")


def outcome(source):
    """'ok' or the first diagnostic code of compiling source as one file."""
    from frontend import Fault
    from modules import compile_path
    SCRATCH.write_text(source)
    try:
        _, _, diagnostics, _ = compile_path(SCRATCH)
    except Fault as fault:
        return fault.diagnostic.code
    except Exception as error:  # noqa: BLE001
        return type(error).__name__
    return diagnostics[0].code if diagnostics else "ok"


def rewrite_crank(value, prefix="", methods=True):
    """Qualified imports and calls for value; prefix holds legacy imports it relies on."""
    lines = prefix.count("\n")
    joined = prefix + value
    before = outcome(joined)
    if before != "ok":
        methods = False  # a fragment or a negative case: only its imports are rewritten
    rewritten = rewrite_source(joined, PLACEHOLDER) if LEGACY.search(joined) else joined
    if methods:
        rewritten = qualify_methods(rewritten)
    if rewritten == joined:
        return value
    new_prefix, _, body = rewritten.partition("\n") if lines == 1 else (None, None, None)
    if lines > 1:
        parts = rewritten.split("\n", lines)
        new_prefix, body = "\n".join(parts[:lines]), parts[lines]
    elif lines == 0:
        new_prefix, body = "", rewritten
    if before != outcome((new_prefix + "\n" if lines else "") + body):
        raise Refusal("rewritten program compiles differently")
    return body


def encode(value, quote, triple):
    body = value.replace("\\", "\\\\")
    if triple:
        body = body.replace(quote * 3, "\\" + quote * 3)
        if body.endswith(quote): body = body[:-1] + "\\" + quote
        return quote * 3 + body + quote * 3
    body = body.replace(quote, "\\" + quote).replace("\n", "\\n").replace("\t", "\\t")
    return quote + body + quote


def literal_parts(text):
    match = re.match(r"([rRbBuUfF]*)('''|\"\"\"|'|\")", text)
    return match.group(1).lower(), match.group(2)


def groups(source):
    """Runs of adjacent plain STRING tokens (implicit concatenation)."""
    run = []
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type == tokenize.STRING:
            run.append(tok); continue
        if tok.type in {tokenize.NL, tokenize.COMMENT} and run:
            continue
        if run: yield run
        run = []
    if run: yield run


def offsets(source):
    starts, total = [0], 0
    for line in source.splitlines(keepends=True):
        total += len(line); starts.append(total)
    return lambda pos: starts[pos[0] - 1] + pos[1]


def rewrite_python(path, report):
    source = path.read_text()
    EXTRA_NAMESPACES.clear()
    for match in re.finditer(r'import \\?"[A-Za-z_]+:([A-Za-z_/]+)\\?"(?:\s+as\s+(\w+))?', source):
        EXTRA_NAMESPACES.add(match.group(2) or match.group(1).rsplit("/", 1)[-1])
    at = offsets(source)
    edits = []
    runs = list(groups(source))
    prefix = ""
    for run in runs:
        if all(literal_parts(tok.string)[0] in {"", "r"} for tok in run):
            value = "".join(ast.literal_eval(tok.string) for tok in run)
            if LEGACY.search(value) and "fn " not in value and value.strip().startswith("import"):
                prefix += value if value.endswith("\n") else value + "\n"
    for run in runs:
        prefixes = [literal_parts(tok.string) for tok in run]
        if any(prefix not in {"", "r"} for prefix, _ in prefixes):
            if any("import core." in tok.string or re.search(r"\w\.\w+\(", tok.string) for tok in run) \
                    and any(LEGACY.search(tok.string) for tok in run):
                report.append(f"skipped {path.name}:{run[0].start[0]}: f/b-string literal")
            continue
        value = "".join(ast.literal_eval(tok.string) for tok in run)
        if not SOURCE_HINT.search(value) or "fn " not in value and not LEGACY.search(value):
            continue
        import_only = LEGACY.search(value) and "fn " not in value
        context = "".join(source.splitlines(keepends=True)[max(0, run[0].start[0] - 4):run[-1].end[0]])
        negative = bool(NEGATIVE.search(context))
        try:
            if import_only:
                rewritten = rewrite_source(value, PLACEHOLDER)
            else:
                use_prefix = prefix if not LEGACY.search(value) and prefix else ""
                try:
                    rewritten = rewrite_crank(value, use_prefix, methods=not negative)
                except Refusal:
                    if not use_prefix: raise
                    rewritten = rewrite_crank(value, "", methods=not negative)
        except Refusal as refusal:
            if LEGACY.search(value):
                report.append(f"refused {path.name}:{run[0].start[0]}: {refusal}")
            continue
        except Exception as error:  # parser crash on a fragment
            if LEGACY.search(value):
                report.append(f"refused {path.name}:{run[0].start[0]}: {type(error).__name__}: {error}")
            continue
        if rewritten == value:
            continue
        prefix, quote = prefixes[0]
        triple = len(quote) == 3
        if len(run) == 1:
            if prefix == "r" and "\\" in rewritten: prefix = ""
            text = (prefix if prefix == "r" else "") + (quote * (3 if triple else 1) + rewritten + quote * (3 if triple else 1)
                                                       if prefix == "r" else encode(rewritten, quote[0], triple))
        else:
            column = run[0].start[1]
            lines = rewritten.splitlines(keepends=True)
            text = ("\n" + " " * column).join(encode(line, quote[0], False) for line in lines) or encode("", quote[0], False)
        if ast.literal_eval("(" + text + ")") != rewritten:
            report.append(f"refused {path.name}:{run[0].start[0]}: re-encoding mismatch")
            continue
        edits.append((at(run[0].start), at(run[-1].end), text))
    if not edits:
        return False
    out, cursor = [], 0
    for start, end, text in edits:
        out.append(source[cursor:start]); out.append(text); cursor = end
    out.append(source[cursor:])
    new = "".join(out)
    ast.parse(new)
    path.write_text(new)
    report.append(f"rewrote {path.name}: {len(edits)} literal(s)")
    return True


def main(argv):
    check = "--check" in argv
    files = [Path(a) for a in argv if a != "--check"]
    report = []
    for file in files:
        if file.name in SKIP: continue
        if check:
            source = file.read_text()
            if LEGACY.search(source): report.append(f"legacy import in {file.name}")
            continue
        rewrite_python(file, report)
    print("\n".join(report))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
