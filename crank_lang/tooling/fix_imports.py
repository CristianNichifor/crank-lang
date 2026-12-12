"""crank fix-imports: rewrite selective core.* imports into qualified collection imports.

`import core.text.{Text,len}` becomes `import "core:text"`, every use of a selected
name is qualified (text.Text, text.len(value)) and value.len() calls of a
selected function become text.len(value). A file is rewritten only when the
rewritten program lowers to the same IR; otherwise the tool refuses it.
"""
from pathlib import Path
import hashlib
import json

from crank_lang.frontend.frontend import Parser, Fault
from crank_lang.frontend.modules import _SELECTIVE_IMPORT, _COLLECTION_IMPORT, bundled_core, resolve_import, compile_path

_TRIVIA = frozenset({"ws", "space", "whitespace", "comment", "newline", "nl", "eof"})
_OPENERS = {")": "(", "]": "["}


class Refusal(Exception):
    """A file the tool will not rewrite; the message says why."""


def _significant(tokens):
    return [t for t in tokens if t.kind not in _TRIVIA and t.text.strip()]


def _receiver_start(tokens, index):
    """Index of the first token of the postfix expression that ends at tokens[index]."""
    while True:
        token = tokens[index]
        if token.text in _OPENERS:
            depth, opener = 0, _OPENERS[token.text]
            while index >= 0:
                if tokens[index].text == token.text: depth += 1
                elif tokens[index].text == opener:
                    depth -= 1
                    if depth == 0: break
                index -= 1
            if index < 0: return None
            before = tokens[index - 1] if index else None
            if before is not None and (before.kind == "id" or before.text in _OPENERS):
                index -= 1
                continue
            return index
        if token.kind not in {"id", "int", "number", "string", "str", "float", "char"}:
            return None
        if index >= 2 and tokens[index - 1].text == ".":
            index -= 2
            continue
        return index


def receiver_start(tokens, index):
    """Like _receiver_start, but a receiver may also end in a literal: T {...} or [N]T {...}."""
    if tokens[index].text != "}":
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
        return _receiver_start(tokens, index)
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
    if index >= 1 and (tokens[index - 1].text in {")", "]", "}"} or tokens[index - 1].kind == "id"):
        return None  # a statement boundary that only the parser can see
    return index


def rewrite_source(source, path):
    """Return the rewritten text of one file (the same text when nothing is selective)."""
    path = Path(path).resolve()
    parser = Parser(source, file=str(path))
    program = parser.program()
    if parser.diagnostics:
        raise Refusal(f"does not parse ({parser.diagnostics[0].code})")
    tokens = _significant(parser.lossless)
    position = {id(t): i for i, t in enumerate(tokens)}
    by_start = {t.start: i for i, t in enumerate(tokens)}
    edits = []      # (start, end, replacement, priority)
    owner = {}      # selected name -> module path within core:
    spans = {}      # module path -> [(first token index, last token index)]
    bound = {}      # module path -> namespace of an existing collection import
    import_tokens = set()
    for node in program.children:
        if node.kind != "import": continue
        first = by_start[node.token.start]
        last = first
        collection = _COLLECTION_IMPORT.fullmatch(node.value)
        if collection:
            while tokens[last].kind not in {"string", "str"} and not tokens[last].text.startswith('"'): last += 1
            if last + 2 < len(tokens) and tokens[last + 1].text == "as": last += 2
            import_tokens.update(range(first, last + 1))
            if collection.group(1) == "core":
                bound.setdefault(collection.group(2), collection.group(3) or collection.group(2).rsplit("/", 1)[-1])
            continue
        while tokens[last].text != "}": last += 1
        import_tokens.update(range(first, last + 1))
        match = _SELECTIVE_IMPORT.fullmatch(node.value)
        if not match or not match.group(1).startswith("core."): continue
        module_name, names = match.group(1), match.group(2).split(",")
        if not bundled_core(resolve_import(path, module_name)): continue
        module_path = module_name.removeprefix("core.").replace(".", "/")
        spans.setdefault(module_path, []).append((first, last))
        for name in names:
            if owner.setdefault(name, module_path) != module_path:
                raise Refusal(f"{name} is selected from both core:{owner[name]} and core:{module_path}")
    if not spans:
        return source
    used = {t.text for i, t in enumerate(tokens)
            if t.kind == "id" and i not in import_tokens and (i == 0 or tokens[i - 1].text != ".")}
    taken = set(bound.values())
    namespace = {}
    for module_path in spans:
        if module_path in bound:
            namespace[module_path] = bound[module_path]
            continue
        natural = module_path.rsplit("/", 1)[-1]
        for candidate in (natural, "core_" + natural):
            if candidate not in used and candidate not in taken: break
        else:
            raise Refusal(f"both {natural} and core_{natural} are already names in this file; "
                          f'rename one, then import "core:{module_path}"')
        namespace[module_path] = candidate
        taken.add(candidate)
    for module_path, module_spans in spans.items():
        spelling = f'import "core:{module_path}"'
        if namespace[module_path] != module_path.rsplit("/", 1)[-1]:
            spelling += " as " + namespace[module_path]
        for number, (first, last) in enumerate(module_spans):
            keep = number == 0 and module_path not in bound
            edits.append((tokens[first].start, tokens[last].end, spelling if keep else "", 0))
    for index, token in enumerate(tokens):
        if token.kind != "id" or token.text not in owner or index in import_tokens: continue
        prefix = namespace[owner[token.text]] + "."
        before = tokens[index - 1].text if index else ""
        after = tokens[index + 1].text if index + 1 < len(tokens) else ""
        if before == ".":
            if after != "(": continue  # A field read that happens to share the name.
            start = _receiver_start(tokens, index - 2)
            if start is None:
                raise Refusal(f"line {token.line}: cannot find the receiver of .{token.text}(...)")
            if tokens[start].kind == "id" and tokens[start].text[:1].isupper() and start == index - 2:
                continue  # Enum.variant(...) constructor.
            empty = tokens[index + 2].text == ")"
            edits.append((tokens[start].start, tokens[start].start, f"{prefix}{token.text}(", -index))
            edits.append((tokens[index - 1].start, tokens[index + 1].end, "" if empty else ", ", 0))
        elif after == ":" and before in {"{", ","}:
            continue  # A field label.
        else:
            edits.append((token.start, token.start, prefix, 1))
    edits.sort(key=lambda edit: (edit[0], edit[1] != edit[0], edit[3]))
    out, cursor = [], 0
    for start, end, text, _ in edits:
        if start < cursor: raise Refusal("overlapping rewrites")
        out.append(source[cursor:start]); out.append(text)
        cursor = end
    out.append(source[cursor:])
    return "".join(out)


def method_call_tokens(path):
    """(start, method) of every value.method(...) call the resolver records in path itself."""
    from crank_lang.frontend.modules import ModuleLoader
    loader = ModuleLoader()
    loader.record_method_calls = True
    try:
        loader.discover(path)
    except Fault as fault:
        raise Refusal(f"does not compile ({fault.diagnostic.code}: {fault.diagnostic.message})") from None
    here = str(Path(path).resolve())
    return {token.start for token, _ in loader.method_calls if str(Path(token.file).resolve()) == here}


def rewrite_method_calls(source, path):
    """method(value, ...) for each recorded value.method(...) call (E808) in this file."""
    starts = method_call_tokens(path)
    if not starts:
        return source
    parser = Parser(source, file=str(Path(path).resolve()))
    parser.program()
    tokens = _significant(parser.lossless)
    edits = []
    for index, token in enumerate(tokens):
        if token.start not in starts: continue
        if index < 2 or tokens[index - 1].text != "." or index + 1 >= len(tokens) or tokens[index + 1].text != "(":
            raise Refusal(f"line {token.line}: unexpected shape around .{token.text}(...)")
        start = receiver_start(tokens, index - 2)
        if start is None:
            raise Refusal(f"line {token.line}: cannot find the receiver of .{token.text}(...)")
        empty = tokens[index + 2].text == ")"
        edits.append((tokens[start].start, tokens[start].start, f"{token.text}(", -index))
        edits.append((tokens[index - 1].start, tokens[index + 1].end, "" if empty else ", ", 0))
    edits.sort(key=lambda edit: (edit[0], edit[1] != edit[0], edit[3]))
    out, cursor = [], 0
    for start, end, text, _ in edits:
        if start < cursor: raise Refusal("overlapping rewrites")
        out.append(source[cursor:start]); out.append(text)
        cursor = end
    out.append(source[cursor:])
    return "".join(out)


def _without_offsets(value):
    """The IR dump minus byte offsets and columns, which a rewrite moves; lines stay."""
    if isinstance(value, dict):
        return {key: _without_offsets(item) for key, item in value.items()
                if key not in {"start", "end", "column"}}
    if isinstance(value, list):
        return [_without_offsets(item) for item in value]
    return value


def ir_sha256(path):
    """Hash of the lowered IR of the program at path, source offsets excluded.

    Raises Refusal when the program does not compile."""
    from crank_lang.ir.ir import lower
    try:
        _, checker, diagnostics, _ = compile_path(path)
        if diagnostics:
            raise Refusal(f"does not compile ({diagnostics[0].code}: {diagnostics[0].message})")
        # As for crank check: a library may export what no C or Wasm caller could use.
        checker.program_only = True
        dump = lower(checker).dump()
    except Fault as fault:
        raise Refusal(f"does not compile ({fault.diagnostic.code}: {fault.diagnostic.message})") from None
    return hashlib.sha256(json.dumps(_without_offsets(dump), sort_keys=True, default=str).encode()).hexdigest()


def fix_file(path, *, check=False, calls=False):
    """Rewrite one file. Returns "unchanged", "would rewrite" or "rewritten"; raises Refusal.

    With calls, every remaining value.method(...) call (E808) also becomes
    method(value, ...); the resolver, not a lexical guess, names the calls.
    """
    path = Path(path)
    source = path.read_text()
    rewritten = rewrite_source(source, path)
    if check and rewritten != source: return "would rewrite"
    if check and calls: return "would rewrite" if method_call_tokens(path) else "unchanged"
    if rewritten == source and not calls: return "unchanged"
    before = ir_sha256(path)
    path.write_text(rewritten)
    try:
        if calls:
            qualified = rewrite_method_calls(rewritten, path)
            if qualified != rewritten:
                rewritten = qualified
                path.write_text(rewritten)
        if rewritten == source: return "unchanged"
        after = ir_sha256(path)
        if after != before: raise Refusal("the rewritten program lowers to different IR")
        if rewrite_source(rewritten, path) != rewritten: raise Refusal("the rewrite is not idempotent")
    except Refusal as refusal:
        path.write_text(source)
        raise Refusal(f"{refusal}; file left unchanged") from None
    except BaseException:
        path.write_text(source)
        raise
    return "rewritten"


def source_files(paths):
    """The .crk (and legacy .uni) files under paths, by default under the current directory."""
    files = []
    for item in paths or ["."]:
        item = Path(item)
        files.extend(sorted([*item.rglob("*.crk"), *item.rglob("*.uni")]) if item.is_dir() else [item])
    return files


def fix_imports(paths, *, check=False, calls=False, out=print):
    """Rewrite every .crk (and legacy .uni) file under paths. Exit status: 0 clean, 1 pending (--check), 2 refused."""
    files = source_files(paths)
    pending = refused = 0
    for file in files:
        try:
            status = fix_file(file, check=check, calls=calls)
        except Refusal as refusal:
            refused += 1
            out(f"refused: {file}: {refusal}")
            continue
        except (OSError, UnicodeDecodeError) as error:
            refused += 1
            out(f"refused: {file}: {error}")
            continue
        if status != "unchanged":
            pending += 1
            out(f"{status}: {file}")
    out(f"{len(files)} file(s): {pending} {'to rewrite' if check else 'rewritten'}, {refused} refused")
    return 2 if refused else (1 if check and pending else 0)
