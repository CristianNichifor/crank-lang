"""Canonical source formatter: one layout, no options, printed from lossless tokens.

The formatter keeps every significant token and comment in order and only
rewrites whitespace, so it cannot change what the parser sees: lines are
kept (the parser reads some line breaks), each line is indented four spaces
per open bracket, runs of spaces collapse to one, a space follows `,` and
`:` and surrounds `->`, assignments and binary operators (found in the
syntax tree, so unary `-` is told from binary), none follows unary `-`,
`!` or `~`, trailing whitespace goes, also from a `//` comment, blank lines collapse to at most one and
the file ends with one newline.
"""
from crank_lang.frontend.frontend import ASSIGNMENTS, Fault, Node, Parser, lex

INDENT = "    "
OPENERS = {"{": "}", "(": ")", "[": "]"}
CLOSERS = {"}", ")", "]"}
# Operators that get one space on each side.
SPACED = {"->", "==", "!=", *ASSIGNMENTS}


def _significant_lines(tokens):
    """Yield, per source line, the non-whitespace tokens and whether a space preceded each."""
    line, spaced = [], False
    for t in tokens:
        if t.kind == "eof": break
        if t.kind == "nl":
            yield line
            line, spaced = [], False
        elif t.kind == "space": spaced = True
        else:
            line.append((t, spaced))
            spaced = False
    yield line


def _operator_roles(root):
    """Return the start offsets of binary operator tokens, of symbolic prefix operator tokens and of
    the fn of each closure literal in the syntax tree."""
    binary, prefix, closures = set(), set(), set()
    stack = [root]
    while stack:
        v = stack.pop()
        if isinstance(v, Node):
            # A match range arm lowers to comparisons that carry the arm's
            # literal token, not an operator token; those are not spaced.
            if v.kind == "binary" and v.token.text == v.value: binary.add(v.token.start)
            elif v.kind == "prefix" and v.token.text in {"-", "!", "~"}: prefix.add(v.token.start)
            elif v.kind == "closure": closures.add(v.token.start)
            stack.extend(v.children)
            stack.extend(v.attrs.values())
            stack.append(v.value)
        elif isinstance(v, (list, tuple)): stack.extend(v)
        elif isinstance(v, dict): stack.extend(v.values())
    return binary, prefix, closures


class _RoleParser(Parser):
    """The parser, also recording the operators that its tree does not keep: the length of an array type becomes
    a number or a sum of names, and program() replaces most constants by their values."""

    def __init__(self, source):
        self.roles = (set(), set(), set())
        self.in_type = False
        super().__init__(source)

    def record(self, node):
        for kept, found in zip(self.roles, _operator_roles(node)): kept |= found

    def typ(self, *args, **kwargs):
        outer, self.in_type = self.in_type, True
        try: return super().typ(*args, **kwargs)
        finally: self.in_type = outer

    def expr(self, *args, **kwargs):
        # Only the outermost expression inside a type; the tree has every other one.
        outer, self.in_type = self.in_type, False
        try: node = super().expr(*args, **kwargs)
        finally: self.in_type = outer
        if outer: self.record(node)
        return node

    def decl(self):
        node = super().decl()
        if node.kind == "const": self.record(node)
        return node


def _range_marks(tokens):
    """Return the start offsets of the ".." and "=" tokens that spell an inclusive range "..="."""
    marks, previous = set(), None
    for t in tokens:
        if t.kind in {"space", "nl", "comment"}: continue
        if t.text == "=" and previous is not None and previous.text == ".." and previous.end == t.start:
            marks.update((previous.start, t.start))
        previous = t
    return marks


def _catch_bars(tokens, binary):
    """Return the start offsets of the opening and of the closing bars of catch |name|."""
    opening, closing = set(), set()
    code = [t for t in tokens if t.kind not in {"space", "nl", "comment"}]
    for word, left, name, right in zip(code, code[1:], code[2:], code[3:]):
        if word.text == "catch" and left.text == right.text == "|" and name.kind == "id":
            # A field or a local named catch can precede two bitwise ORs.
            if left.start in binary: continue
            opening.add(left.start); closing.add(right.start)
    return opening, closing


def _gap(prev, cur, had_space, binary=frozenset(), prefix=frozenset(), ranges=frozenset(), bars=(frozenset(), frozenset()),
         closures=frozenset()):
    """The text between two tokens on one line."""
    a, b = prev.text, cur.text
    if cur.kind == "comment": return " "
    # catch |name| handler: the bars hug the name.
    if prev.start in bars[0] or cur.start in bars[1]: return ""
    if prev.start in bars[1] or cur.start in bars[0]: return " "
    # "..=" is one spelling: nothing on either side of it or inside it.
    if prev.start in ranges or cur.start in ranges: return ""
    if prev.start in binary or cur.start in binary: return " "
    # A space after unary - or ! goes; before another operator it stays so
    # that the two never lex as one token (- > is not ->).
    if prev.start in prefix and cur.kind != "op": return ""
    # fn (a, b) { ... } is a literal; fn(i32) is a type.
    if prev.start in closures and b == "(": return " "
    if a in SPACED or b in SPACED: return " "
    if a in {",", ":"}: return "" if b in CLOSERS else " "
    if a == "." and b == "{": return ""
    if b == "{" and a not in OPENERS: return " "
    if b in {",", ":", ";"} or a in OPENERS or b in CLOSERS: return "" if not had_space else " "
    return " " if had_space else ""


def _text(token):
    """The text to print. Blanks at the end of a /// line stay: they can be part of the input of a documentation
    example, and two of them are a line break in Markdown."""
    return token.text.rstrip(" \t") if token.kind == "comment" and not token.text.startswith("///") else token.text


def format_source(source):
    """Return the formatted text, or None when the source does not lex or parse."""
    # The lexer otherwise includes the CR in comment tokens, making editor
    # edits mix CRLF on comment lines with LF on code lines.
    newline = "\n"
    if "\r" in source:
        if source.count("\r") == source.count("\r\n") == source.count("\n"):
            newline = "\r\n"
        # Match the module loader's universal newlines, including lone CR.
        source = source.replace("\r\n", "\n").replace("\r", "\n")
    tokens, diagnostics = lex(source)
    if diagnostics: return None
    if any("\n" in t.text for t in tokens if t.kind != "nl"): return None
    try:
        parser = _RoleParser(source)
    except Fault: return None
    try:
        parser.record(parser.program())
        binary, prefix, closures = parser.roles
    except RecursionError: return None
    if parser.diagnostics: return None
    ranges, bars = _range_marks(tokens), _catch_bars(tokens, binary)
    out, depth, blank = [], 0, False
    for line in _significant_lines(tokens):
        if not line:
            blank = bool(out)
            continue
        if blank: out.append("")
        blank = False
        leading = 0
        while leading < len(line) and line[leading][0].text in CLOSERS: leading += 1
        parts = [INDENT * max(depth - leading, 0)]
        prev = None
        for t, had_space in line:
            if prev is not None: parts.append(_gap(prev, t, had_space, binary, prefix, ranges, bars, closures))
            parts.append(_text(t))
            if t.text in OPENERS: depth += 1
            elif t.text in CLOSERS: depth = max(depth - 1, 0)
            prev = t
        out.append("".join(parts))
    return newline.join(out) + newline if out else ""


def format_file(path, *, check=False, skip_invalid=False):
    """Format one file in place, or with `check` only report it; return the exit status.

    With `skip_invalid`, a file that does not lex or parse (a syntax-rejection
    fixture) is left alone and counts as formatted.
    """
    import sys
    from pathlib import Path
    from crank_lang.frontend.frontend import compile_source
    p = Path(path)
    raw = p.read_bytes()
    try: source = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        before = raw[:error.start].decode("utf-8")
        line = before.count("\n") + 1
        print(f"{path}:{line}:{len(before) - before.rfind(chr(10))}: error[E001]: The file is not valid UTF-8: "
              f"byte {error.start} is \\x{raw[error.start]:02x}\n  help: Save the file as UTF-8.", file=sys.stderr)
        return 1
    formatted = format_source(source)
    if formatted is None:
        if skip_invalid: return 0
        _, _, _, diagnostics = compile_source(source)
        for d in diagnostics[:1]: print(d.render(source, path), file=sys.stderr)
        print(f"{path}: not formatted (lexical or parse error)", file=sys.stderr)
        return 1
    if formatted == source: return 0
    if check:
        print(f"{path}: needs formatting", file=sys.stderr)
        return 1
    p.write_bytes(formatted.encode("utf-8"))
    return 0


def significant(source):
    """Contract (a): the token stream without whitespace."""
    return [(t.kind, _text(t)) for t in lex(source)[0] if t.kind not in {"space", "nl"}]
