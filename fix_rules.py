"""The rules of crank fix: each finds places in one parsed file and the edits that rewrite them.

A rule may refuse a place itself when it knows the reason; source_fixes.py
proves the others by compiling the rewritten file.
"""
from dataclasses import dataclass

from error_handlers import nodes_of
from fix_imports import Refusal
from frontend import LEAVING, VOID, Node, Parser, enum_path

CLOSE = {"(": ")", "[": "]", "{": "}"}


@dataclass
class Place:
    """One site: the edits (start, end, text) that rewrite it, or why it is refused."""
    rule: str
    line: int
    edits: list
    refused: str = ""


@dataclass
class Statement:
    node: Node
    first: int      # token indexes, both included
    last: int


class SpanParser(Parser):
    """The parser, also recording the token span of every statement, block and declaration."""

    def __init__(self, source, path=""):
        super().__init__(source, file=str(path))
        self.source = source
        self.open = [[]]
        self.blocks = []        # (index of "{", index of "}", [Statement])
        self.by_body = {}       # id of a statement list -> its entry in blocks
        self.functions = []
        self.declarations = []  # (start offset, end offset, node)
        self.records = []
        self.calls = []
        self.arrays = []

    def decl(self):
        first = self.pos
        node = super().decl()
        if node.kind == "fn" and not any(node is fn for fn in self.functions[-1:]): self.functions.append(node)  # pub fn is read twice
        self.declarations.append((self.tokens[first].start, self.tokens[self.pos - 1].end, node))
        return node

    def block(self):
        first = self.pos
        self.open.append([])
        try: body = super().block()
        finally: statements = self.open.pop()
        entry = (first, self.pos - 1, statements)
        self.blocks.append(entry)
        self.by_body[id(body)] = (entry, body)
        return body

    def stmt(self):
        first = self.pos
        self.open.append([])  # the if of an else if belongs to no block
        try: node = super().stmt()
        finally: self.open.pop()
        self.open[-1].append(Statement(node, first, self.pos - 1))
        return node

    def record_literal(self, *args, **options):
        node = super().record_literal(*args, **options)
        self.records.append(node)
        return node

    def finish(self):
        """Parse everything; raises Refusal when the file does not parse."""
        tree = self.program()
        if self.diagnostics:
            raise Refusal(f"does not parse ({self.diagnostics[0].code}: {self.diagnostics[0].message})")
        self.at = {t.start: i for i, t in enumerate(self.tokens)}
        self.match, waiting = {}, []
        for i, t in enumerate(self.tokens):
            if t.kind != "op": continue
            if t.text in CLOSE: waiting.append(i)
            elif t.text in CLOSE.values() and waiting: self.match[waiting.pop()] = i
        self.comments = [t for t in self.lossless if t.kind == "comment"]
        seen = set()
        for node in nodes_of([d[2] for d in self.declarations]):
            if id(node) in seen: continue
            seen.add(id(node))
            if node.kind == "call": self.calls.append(node)
            elif node.kind == "array": self.arrays.append(node)
        return tree

    def commented(self, start, end):
        return any(start <= t.start < end for t in self.comments)

    def declaration(self, offset):
        """The number of the innermost declaration at offset: a method, not the impl around it."""
        around = [(end - start, i) for i, (start, end, _) in enumerate(self.declarations) if start <= offset < end]
        return min(around)[1] if around else None

    def ends_statement(self, index):
        """Whether nothing after token index can continue the expression that ends there."""
        after = self.tokens[index + 1]
        if after.kind == "eof" or after.text in {"}", ";", ")", "]", ","}: return True
        return after.line > self.tokens[index].line and after.kind == "id" and after.text not in {"and", "or", "catch", "as"}

    def removal(self, first, last):
        """The edit that removes whole statements, with their lines when nothing else is on them."""
        text = self.source
        start, end = self.tokens[first].start, self.tokens[last].end
        before = text.rfind("\n", 0, start) + 1
        stop = text.find("\n", end)
        stop = len(text) if stop < 0 else stop
        if text[before:start].strip() == "" and text[end:stop].strip() == "":
            if text[stop:].lstrip().startswith("}"):
                while before and text[text.rfind("\n", 0, before - 1) + 1:before].strip() == "":
                    before = text.rfind("\n", 0, before - 1) + 1
            return before, min(stop + 1, len(text)), ""
        while end < stop and text[end] in " \t": end += 1
        return start, end, ""


def fail_statements(p):
    """return fail(X) -> fail X"""
    for i, t in enumerate(p.tokens[:-2]):
        if t.text != "return" or p.tokens[i + 1].text != "fail" or p.tokens[i + 2].text != "(": continue
        close = p.match[i + 2]
        inside = p.tokens[i + 3]
        place = Place("fail", t.line, [(t.start, inside.start, "fail "), (p.tokens[close].start, p.tokens[close].end, "")])
        if inside.line != t.line or p.tokens[close - 1].line != p.tokens[close].line:
            # fail takes its error from its own line.
            place.edits = [(t.start, inside.start, "fail "), (p.tokens[close - 1].end, p.tokens[close].end, "")]
        if p.tokens[close - 1].text == ",": place.refused = "the argument ends with a comma"
        elif p.commented(t.start, inside.start) or p.commented(p.tokens[close - 1].end, p.tokens[close].end):
            place.refused = "a comment would be lost"
        elif not p.ends_statement(close): place.refused = "the next line could continue the expression"
        yield place


def leaving_handlers(p):
    """A catch |e| { fail X } -> A catch fail X, when e is unused"""
    for first, last, statements in p.blocks:
        if first < 4 or p.tokens[first - 1].text != "|" or p.tokens[first - 4].text != "catch": continue
        if len(statements) != 1 or p.tokens[first + 1].text not in LEAVING: continue
        name = p.tokens[first - 2]
        stop = statements[0].last
        if p.tokens[stop].text == ";": stop -= 1
        if any(t.kind == "id" and t.text == name.text for t in p.tokens[first + 1:last]): continue
        after = p.tokens[last + 1]
        catch = p.tokens[first - 4]
        place = Place("catch-exit", catch.line, [(catch.end, p.tokens[first + 1].start, " "),
                                                 (p.tokens[stop].end, p.tokens[last].end, "")])
        if p.commented(catch.end, p.tokens[first + 1].start) or p.commented(p.tokens[stop].end, p.tokens[last].end):
            place.refused = "a comment would be lost"
        elif not (p.ends_statement(last) or after.text == "{"):
            place.refused = "the handler is not the end of the expression"
        yield place


def unit_variants(p):
    """Enum.Variant() -> Enum.Variant"""
    for node in p.calls:
        callee = node.children[0]
        if len(node.children) != 1 or callee.kind != "member" or not callee.value[:1].isupper() or not enum_path(callee.children[0]): continue
        index = p.at.get(node.token.start)
        if index is None or p.tokens[index].text != "(" or p.tokens[index + 1].text != ")": continue
        place = Place("unit-variants", node.token.line, [(node.token.start, p.tokens[index + 1].end, "")])
        if p.commented(node.token.start, p.tokens[index + 1].end): place.refused = "a comment would be lost"
        yield place


def field_shorthand(p):
    """Entry { level: level } -> Entry { level }"""
    for record in p.records:
        for name, value in record.attrs["fields"].items():
            if value.kind != "name" or value.value != name: continue
            index = p.at[value.token.start]
            if p.tokens[index - 1].text != ":" or p.tokens[index - 2].text != name or p.tokens[index + 1].text not in {",", "}"}: continue
            key = p.tokens[index - 2]
            place = Place("field-shorthand", key.line, [(key.end, value.token.end, "")])
            if p.commented(key.end, value.token.start): place.refused = "a comment would be lost"
            yield place


def final_returns(p):
    """The bare return that ends a !void function goes"""
    for fn in p.functions:
        returned = fn.attrs.get("return")
        if returned is None or returned.name != "error" or returned.elem != VOID or id(fn.children) not in p.by_body: continue
        statements = p.by_body[id(fn.children)][0][2]
        if not statements: continue
        final = statements[-1]
        if final.node.kind != "return" or final.node.children or p.tokens[final.first].text != "return": continue
        yield Place("final-return", p.tokens[final.first].line, [p.removal(final.first, final.last)])


# In the order they run: no rule makes a new place for one before it.
SYNTAX_RULES = {"fail": fail_statements, "catch-exit": leaving_handlers, "unit-variants": unit_variants,
                "field-shorthand": field_shorthand, "final-return": final_returns}
RULES = dict(SYNTAX_RULES)
# Whether a place qualifies is the checker's answer, so one it rejects was never a place.
TYPED_RULES = frozenset()
