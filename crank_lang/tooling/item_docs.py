"""Opt-in resolution for top-level item documentation."""
from bisect import bisect_right
from collections import Counter
from functools import cached_property
import json
from pathlib import Path
import re

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.tooling.doc_tests import _FENCE, _examples

_NAME = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", re.ASCII)
_MARKUP = re.compile(r"\\[^\n]|`+|\[|\{")
_REFERENCE = re.compile(r"^\s{0,3}\[([^\]]+)\]:\s*\S")
_ITEMS = {
    "fn", "foreign_allocator", "type", "context", "enum", "trait",
    "impl", "const", "type_alias", "keypolicy", "test",
}


def _groups(comments, lines):
    group = []
    for comment in comments:
        alone = not lines[comment.line - 1][:comment.col - 1].strip()
        if group and (not alone or group[-1].line + 1 != comment.line):
            yield group
            group = []
        if alone:
            group.append(comment)
        else:
            yield [comment]
    if group:
        yield group


def _balanced(text, start, opening, closing):
    depth = 1
    escaped = False
    for i in range(start + 1, len(text)):
        char = text[i]
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == opening:
            depth += 1
        elif char == closing:
            depth -= 1
            if depth == 0:
                return i
    return None


def _prose(lines):
    """Leave fences and reference definitions blank while preserving line positions."""
    fence = None
    references = set()
    prose = []
    for line in lines:
        match = _FENCE.match(line)
        if fence:
            if match and match[1].startswith(fence) and not match[2]:
                fence = None
        elif match:
            fence = match[1]
        elif reference := _REFERENCE.match(line):
            references.add(" ".join(reference[1].split()).casefold())
        else:
            prose.append(line)
            continue
        prose.append(" " * len(line))
    return "\n".join(prose), references


def _mentions(lines):
    prose, references = _prose(lines)
    position = 0
    while match := _MARKUP.search(prose, position):
        opening = match[0]
        position = match.end()
        if opening.startswith("\\"):
            continue
        if opening.startswith("`"):
            close = re.search(r"(?<!`)" + opening + r"(?!`)", prose[position:])
            if close:
                position += close.end()
            continue
        closing = "]" if opening == "[" else "}"
        end = _balanced(prose, match.start(), opening, closing)
        if end is None:
            continue
        target = prose[position:end]
        position = end + 1
        if opening == "[":
            if prose[position:position + 1] == "(":
                destination = _balanced(prose, position, "(", ")")
                if destination is not None:
                    position = destination + 1
                    continue
            label = target
            if prose[position:position + 1] == "[":
                reference = _balanced(prose, position, "[", "]")
                if reference is not None:
                    label = prose[position + 1:reference] or target
                    if " ".join(label.split()).casefold() in references:
                        position = reference + 1
                        continue
            if " ".join(target.split()).casefold() in references or not _NAME.fullmatch(target):
                continue
        yield match.start(), position - match.start(), opening, target


class _Symbols:
    def __init__(self, path, index, program, checker, traits):
        self.path = str(path)
        self.index = index
        self.names = Counter(name for _, kind, name in index["declarations"]
                             if kind in _ITEMS - {"impl", "test"})
        self.records = {**{node.value: node for node in program.children
                           if node.kind in {"type", "context", "enum"}}, **checker.records}
        self.traits = traits

    def link(self, name):
        parts = name.split(".")
        if self.names[parts[0]] > 1:
            return False
        for width in range(len(parts), 0, -1):
            owner = ".".join(parts[:width])
            rest = parts[width:]
            symbol = self.index["symbols"].get(owner)
            alias = self.index["aliases"].get(owner)
            if alias is not None:
                symbol = self.index["symbols"].get(alias.name, alias.name)
            if not rest:
                if symbol is not None or owner in self.index["constants"] or self.names[owner] == 1:
                    return True
            elif len(rest) == 1 and symbol is not None:
                if rest[0] in self.traits.get(symbol, ()):
                    return True
                record = self.records.get(symbol)
                if record and any(child.value == rest[0] and child.kind in {"field", "variant_decl"}
                                  and (not child.attrs.get("private") or child.token.file == self.path)
                                  for child in record.children):
                    return True
        return False

    def constant(self, name):
        if not _NAME.fullmatch(name) or self.names[name] > 1:
            return None
        value, _ = self.index["constants"].get(name, (None, None))
        return json.dumps(value, ensure_ascii=False) if type(value) in (str, bool, int) else None


class _Source:
    """Map original code-point positions to UTF-8 byte ranges."""

    def __init__(self, path):
        self.path = str(path)
        self.text = path.read_bytes().decode("utf-8")

    @cached_property
    def lines(self):
        return self.text.split("\n")

    @cached_property
    def positions(self):
        offsets = []
        character = byte = 0
        for line in self.lines:
            offsets.append((character, byte))
            character += len(line) + 1
            byte += len(line.encode("utf-8")) + 1
        return offsets, (character - 1, byte - 1)

    def offset(self, line, column):
        offsets, end = self.positions
        if line > len(offsets):
            return end
        character, byte = offsets[line - 1]
        prefix = self.lines[line - 1][:column - 1]
        return character + len(prefix), byte + len(prefix.encode("utf-8"))

    def place(self, line, column, length=1, *, end=None):
        character, byte = self.offset(line, column)
        end_character, end_byte = self.offset(*(end if end is not None else (line, column + length)))
        return {"file": self.path, "line": line, "column": column,
                "byte_offset": byte, "length": end_character - character, "byte_length": end_byte - byte}


def check(path):
    """Check item blocks and return their attached examples without running them."""
    path = Path(path).resolve()
    source = _Source(path)
    if "///" not in source.text:
        return [], [], []

    loader = ModuleLoader(item_docs=True)
    try:
        program, checker, diagnostics, _ = loader.load(path)
    except Fault as fault:
        diagnostics = [fault.diagnostic]
    faults = []
    sources = {"": source, str(path): source}
    for diagnostic in diagnostics:
        if diagnostic.code.startswith("W"):
            continue
        token = diagnostic.token
        if token.file not in sources:
            try:
                sources[token.file] = _Source(Path(token.file))
            except (OSError, UnicodeError):
                sources[token.file] = None
        original = sources[token.file]
        site = (original.place(token.line, token.col, len(token.text)) if original is not None else
                {"file": token.file, "line": token.line, "column": token.col})
        faults.append({**site, "code": diagnostic.code, "message": diagnostic.message})
    if faults:
        return [], faults, []

    index = loader.item_docs
    symbols = _Symbols(path, index, program, checker, getattr(loader, "trait_table", {}))
    starts, occurrences = {}, Counter()
    for token, kind, name in index["declarations"]:
        occurrences[kind, name] += 1
        starts.setdefault(token.line, (token, kind, name, occurrences[kind, name]))
    items, attached = [], []
    for group in _groups(index["comments"], source.lines):
        first, last = group[0], group[-1]
        document = starts.get(last.line + 1)
        if document is None or document[1] not in _ITEMS or source.lines[first.line - 1][:first.col - 1].strip():
            faults.append({**source.place(first.line, first.col, 3), "code": "E820",
                           "message": "Item documentation must immediately precede a top-level declaration"})
            continue
        declaration, kind, name, occurrence = document
        contents = [token.text[3:].removeprefix(" ") for token in group]
        breaks = [0]
        for content in contents:
            breaks.append(breaks[-1] + len(content) + 1)

        def content_position(row, column):
            comment = group[row]
            prefix = len(comment.text) - len(contents[row])
            return comment.line, comment.col + prefix + column

        mentions = []
        for offset, length, opening, target in _mentions(contents):
            row = bisect_right(breaks, offset) - 1
            last_row = bisect_right(breaks, offset + length - 1) - 1
            start = content_position(row, offset - breaks[row])
            end = content_position(last_row, offset + length - breaks[last_row])
            site = source.place(*start, end=end)
            if opening == "[":
                if symbols.link(target):
                    mentions.append({**site, "symbol": target})
                else:
                    faults.append({**site, "code": "E821",
                                   "message": f"Documentation link {target!r} does not name one visible declaration or member"})
            elif (rendered := symbols.constant(target)) is not None:
                mentions.append({**site, "constant": target, "rendered": rendered})
            else:
                faults.append({**site, "code": "E822",
                               "message": f"Documentation substitution {target!r} must name a visible scalar or string constant"})
        ids = []
        for ordinal, example in enumerate(_examples(path, [(token.line, text) for token, text in zip(group, contents)]), 1):
            identity = {"file": source.path, "kind": kind, "name": name, "occurrence": occurrence, "ordinal": ordinal}
            ids.append(identity)
            open_line, close_line = example.fence
            open_row, close_row = open_line - first.line, close_line - first.line
            opening = contents[open_row]
            start = content_position(open_row, len(opening) - len(opening.lstrip()))
            end = content_position(close_row, len(contents[close_row].rstrip()))
            attached.append((example, {"id": identity, "span": source.place(*start, end=end)}))
        documentation_span = source.place(first.line, first.col, end=(last.line, last.col + len(last.text)))
        items.append({**source.place(declaration.line, declaration.col, len(declaration.text)),
                      "kind": kind, "name": name, "mentions": mentions, "example_ids": ids,
                      "documentation_span": documentation_span})
    return items, faults, attached
