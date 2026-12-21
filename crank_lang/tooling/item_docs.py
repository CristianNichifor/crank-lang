"""Opt-in resolution for top-level item documentation."""
from bisect import bisect_right
from collections import Counter
import json
from pathlib import Path
import re

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.tooling.doc_tests import _FENCE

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


def check(path):
    """Return checked items and diagnostics with locations in the original UTF-8 bytes."""
    path = Path(path).resolve()
    source = path.read_bytes().decode("utf-8")
    if "///" not in source:
        return [], []
    lines = source.split("\n")
    offsets = []
    end = 0
    for line in lines:
        offsets.append(end)
        end += len(line.encode("utf-8")) + 1
    end = len(source.encode("utf-8"))

    def place(line, column, length=1):
        offset = offsets[line - 1] + len(lines[line - 1][:column - 1].encode("utf-8")) if line <= len(lines) else end
        return {"file": str(path), "line": line, "column": column, "byte_offset": offset, "length": length}

    loader = ModuleLoader(item_docs=True)
    try:
        program, checker, diagnostics, _ = loader.load(path)
    except Fault as fault:
        diagnostics = [fault.diagnostic]
    faults = []
    for diagnostic in diagnostics:
        if diagnostic.code.startswith("W"):
            continue
        token = diagnostic.token
        site = (place(token.line, token.col, len(token.text)) if token.file in ("", str(path)) else
                {"file": token.file, "line": token.line, "column": token.col})
        faults.append({**site, "code": diagnostic.code, "message": diagnostic.message})
    if faults:
        return [], faults

    index = loader.item_docs
    symbols = _Symbols(path, index, program, checker, getattr(loader, "trait_table", {}))
    starts = {}
    for token, kind, name in index["declarations"]:
        starts.setdefault(token.line, (token, kind, name))
    items = []
    for group in _groups(index["comments"], lines):
        first, last = group[0], group[-1]
        document = starts.get(last.line + 1)
        if document is None or document[1] not in _ITEMS or lines[first.line - 1][:first.col - 1].strip():
            faults.append({**place(first.line, first.col, 3), "code": "E820",
                           "message": "Item documentation must immediately precede a top-level declaration"})
            continue
        declaration, kind, name = document
        contents = [token.text[3:].removeprefix(" ") for token in group]
        breaks = [0]
        for content in contents:
            breaks.append(breaks[-1] + len(content) + 1)
        mentions = []
        for offset, length, opening, target in _mentions(contents):
            row = bisect_right(breaks, offset) - 1
            comment = group[row]
            prefix = len(comment.text) - len(contents[row])
            site = place(comment.line, comment.col + prefix + offset - breaks[row], length)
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
        items.append({**place(declaration.line, declaration.col), "kind": kind, "name": name, "mentions": mentions})
    return items, faults
