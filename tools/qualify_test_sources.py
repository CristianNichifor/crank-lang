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
from crank_lang.frontend.frontend import Parser  # noqa: E402
from crank_lang.tooling.fix_imports import rewrite_source, Refusal, _significant, receiver_start  # noqa: E402
from crank_lang.frontend.modules import _COLLECTION_IMPORT  # noqa: E402

SKIP = {"test_fix_imports.py", "test_collection_deprecations.py", "test_qualify_test_sources.py"}
# A literal near these words pins a legacy form on purpose and is left alone.
KEEP = re.compile(r"E80[678]|deprecat|legacy\.crk|shadow")
LEGACY = re.compile(r"import core\.[A-Za-z0-9_.]+\.\{")
SOURCE_HINT = re.compile(r"\bfn\s+\w+\s*\(|\bimport\b")
PLACEHOLDER = str(ROOT / "tests" / "_inline_source.crk")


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


SCRATCH = Path(__import__("os").environ.get("QUALIFY_SCRATCH", "/tmp")) / "qualify_inline.crk"
NEGATIVE = re.compile(r"assertRaises|reject|[Ff]ault|diagnostic|E[0-9]{3}|error|fails")


def outcome(source):
    """'ok' or the first diagnostic code of compiling source as one file."""
    from crank_lang.frontend.frontend import Fault
    from crank_lang.frontend.modules import compile_path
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


def constant_names(constant):
    """{selected name: namespace} that the rewritten import constant binds."""
    rewritten = rewrite_source(constant, PLACEHOLDER)
    bound = {}
    for match in re.finditer(r'import "core:([A-Za-z0-9_/]+)"(?:\s+as\s+(\w+))?', rewritten):
        bound[match.group(1)] = match.group(2) or match.group(1).rsplit("/", 1)[-1]
    names = {}
    for match in re.finditer(r"import core\.([A-Za-z0-9_.]+)\.\{([^}]*)\}", constant):
        module_path = match.group(1).replace(".", "/")
        for name in match.group(2).split(","):
            names[name.strip()] = bound[module_path]
    return names


def lexical_qualify(fragment, names):
    """Qualify selected names in a fragment that does not parse on its own."""
    tokens = _significant(Parser(fragment, file=PLACEHOLDER).lossless)
    edits = []
    for index, token in enumerate(tokens):
        if token.kind != "id" or token.text not in names: continue
        before = tokens[index - 1].text if index else ""
        after = tokens[index + 1].text if index + 1 < len(tokens) else ""
        if before in {".", "fn", "let", "mut", "type", "for"}: continue
        if after == ":" and before in {"{", ","}: continue
        if after == "=" and before not in {"(", ","}: continue
        if after != "(" and not token.text[:1].isupper(): continue  # prose, not a call
        edits.append(token.start)
    out, cursor = [], 0
    for start in edits:
        out.append(fragment[cursor:start])
        token_text = next(t.text for t in tokens if t.start == start)
        out.append(names[token_text] + ".")
        cursor = start
    out.append(fragment[cursor:])
    return "".join(out)


def lexical_fallback(value, constants):
    """lexical_qualify with the import constant whose names the fragment uses most."""
    words = re.findall(r"[A-Za-z_][A-Za-z0-9_]*", value)
    scored = []
    for constant in constants:
        names = constant_names(constant)
        used = {word: names[word] for word in words if word in names}
        scored.append((len(used), used))
    scored.sort(key=lambda item: -item[0])
    if not scored or scored[0][0] == 0:
        return value
    best = scored[0]
    if any(score == best[0] and used != best[1] for score, used in scored[1:]):
        return value  # two constants bind the same words to different namespaces
    return lexical_qualify(value, best[1])


def split_fstring(inner):
    """(text, fields) of an f-string body: fields become __field_N__ identifiers."""
    out, fields, index = [], [], 0
    while index < len(inner):
        pair = inner[index:index + 2]
        if pair in ("{{", "}}"):
            out.append(pair[0]); index += 2; continue
        if inner[index] == "{":
            depth, end = 0, index
            while end < len(inner):
                if inner[end] == "{": depth += 1
                elif inner[end] == "}":
                    depth -= 1
                    if depth == 0: break
                end += 1
            out.append(f"__field_{len(fields)}__"); fields.append(inner[index:end + 1]); index = end + 1
            continue
        out.append(inner[index]); index += 1
    return "".join(out), fields


def join_fstring(text, fields):
    text = text.replace("{", "{{").replace("}", "}}")
    for number, field in enumerate(fields):
        text = text.replace(f"__field_{number}__", field)
    return text


def rewrite_fstring(token, constants):
    """The rewritten token text of a plain triple- or single-quoted f-string, or None."""
    kind, quote = literal_parts(token.string)
    if kind != "f": return None
    inner = token.string[len(kind) + len(quote):-len(quote)]
    escaped = "\\" in inner
    if escaped:
        # Only a single-quoted fragment whose escapes are all \\n is decoded.
        if len(quote) == 3 or inner.replace("\\n", "").count("\\"): return None
        inner = inner.replace("\\n", "\n")
    value, fields = split_fstring(inner)
    if "fn " not in value:
        rewritten = lexical_fallback(value, constants) if constants else value
        if rewritten == value or any(f"__field_{n}__" not in rewritten for n in range(len(fields))):
            return None
        body = join_fstring(rewritten, fields)
        return "f" + quote + (body.replace("\n", "\\n") if escaped else body) + quote
    if LEGACY.search(value):
        rewritten = rewrite_source(value, PLACEHOLDER)
    else:
        rewritten = value
        for candidate in constants:
            try:
                rewritten = rewrite_crank(value, candidate, methods=False)
            except Refusal:
                continue
            if rewritten != value: break
    if rewritten == value and constants:
        rewritten = lexical_fallback(value, constants)
    if rewritten == value: return None
    if any(f"__field_{n}__" not in rewritten for n in range(len(fields))): return None
    body = join_fstring(rewritten, fields)
    return "f" + quote + (body.replace("\n", "\\n") if escaped else body) + quote


class Literal:
    """A string literal token; f-strings (several tokens since Python 3.12) as one."""
    def __init__(self, string, start, end):
        self.string, self.start, self.end = string, start, end


def groups(source):
    """Runs of adjacent string literals (implicit concatenation)."""
    at = offsets(source)
    fstring_start = getattr(tokenize, "FSTRING_START", None)
    fstring_end = getattr(tokenize, "FSTRING_END", None)
    run, depth, opened = [], 0, None
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if fstring_start is not None and tok.type == fstring_start:
            if depth == 0: opened = tok.start
            depth += 1
            continue
        if fstring_end is not None and tok.type == fstring_end:
            depth -= 1
            if depth == 0:
                run.append(Literal(source[at(opened):at(tok.end)], opened, tok.end))
            continue
        if depth:
            continue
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
    for match in re.finditer(r'import \\?"[A-Za-z_]+:([A-Za-z0-9_/]+)\\?"(?:\s+as\s+(\w+))?', source):
        EXTRA_NAMESPACES.add(match.group(2) or match.group(1).rsplit("/", 1)[-1])
    at = offsets(source)
    edits = []
    runs = list(groups(source))
    constants = []  # import-only literals other literals are concatenated after
    for run in runs:
        if all(literal_parts(tok.string)[0] in {"", "r"} for tok in run):
            value = "".join(ast.literal_eval(tok.string) for tok in run)
            if LEGACY.search(value) and "fn " not in value and value.strip().startswith("import"):
                constants.append(value if value.endswith("\n") else value + "\n")
    for run in runs:
        prefixes = [literal_parts(tok.string) for tok in run]
        if len(run) == 1 and prefixes[0][0] == "f":
            try:
                text = rewrite_fstring(run[0], constants)
            except Exception as error:  # noqa: BLE001
                text = None
                report.append(f"refused {path.name}:{run[0].start[0]}: f-string: {error}")
            if text is not None:
                edits.append((at(run[0].start), at(run[0].end), text))
            continue
        if any(kind not in {"", "r"} for kind, _ in prefixes):
            if any("import core." in tok.string or re.search(r"\w\.\w+\(", tok.string) for tok in run) \
                    and any(LEGACY.search(tok.string) for tok in run):
                report.append(f"skipped {path.name}:{run[0].start[0]}: f/b-string literal")
            continue
        value = "".join(ast.literal_eval(tok.string) for tok in run)
        if constants and "fn " not in value and not LEGACY.search(value) and "\n" not in value.rstrip("\n"):
            # A one-line statement spliced into a body built from an import constant.
            context = "".join(source.splitlines(keepends=True)[max(0, run[0].start[0] - 4):run[-1].end[0]])
            if KEEP.search(context): continue
            try:
                rewritten = lexical_fallback(value, constants)
            except Exception:  # noqa: BLE001
                continue
            if rewritten != value:
                string_prefix, quote = prefixes[0]
                text = encode(rewritten, quote[0], len(quote) == 3) if len(run) == 1 else None
                if text is not None and ast.literal_eval("(" + text + ")") == rewritten:
                    edits.append((at(run[0].start), at(run[-1].end), text))
            continue
        if not SOURCE_HINT.search(value) or "fn " not in value and not LEGACY.search(value):
            continue
        import_only = LEGACY.search(value) and "fn " not in value
        context = "".join(source.splitlines(keepends=True)[max(0, run[0].start[0] - 4):run[-1].end[0]])
        negative = bool(NEGATIVE.search(context))
        if KEEP.search(context):
            continue
        try:
            if import_only:
                rewritten = rewrite_source(value, PLACEHOLDER)
            else:
                # Try each import constant as this literal's prefix, then none.
                candidates = ([] if LEGACY.search(value) else constants) + [""]
                rewritten, refusal = value, None
                for candidate in candidates:
                    try:
                        rewritten = rewrite_crank(value, candidate, methods=not negative)
                    except Refusal as error:
                        refusal = refusal or error
                        continue
                    if rewritten != value: break
                if rewritten == value and refusal and LEGACY.search(value): raise refusal
                if rewritten == value and constants and refusal and "does not parse" in str(refusal):
                    rewritten = lexical_fallback(value, constants)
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
        string_prefix, quote = prefixes[0]
        triple = len(quote) == 3
        if len(run) == 1:
            if string_prefix == "r" and "\\" in rewritten: string_prefix = ""
            text = ("r" + quote + rewritten + quote if string_prefix == "r"
                    else encode(rewritten, quote[0], triple))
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
