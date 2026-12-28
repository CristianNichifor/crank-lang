"""The rules of crank fix: each finds places in one parsed file and the edits that rewrite them.

A rule may refuse a place itself when it knows the reason; source_fixes.py
proves the others by compiling the rewritten file.
"""
from dataclasses import dataclass
import re

from crank_lang.frontend.error_handlers import nodes_of
from crank_lang.frontend.frontend import LEAVING, VOID, Node, Parser, Ty

CLOSE = {"(": ")", "[": "]", "{": "}"}


class Refusal(Exception):
    """A file crank fix will not rewrite; the message says why."""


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
        self.closures = []      # (index of "fn", literal, index of "{")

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

    def closure_literal(self, token):
        first = self.pos - 1
        node = super().closure_literal(token)
        self.closures.append((first, node, self.blocks[-1][0]))  # its own block is the last one closed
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


def grouped_token(p, token):
    """Include only matched parentheses immediately enclosing this single token."""
    first = last = p.at[token.start]
    while first and p.tokens[first - 1].text == "(" and p.match.get(first - 1) == last + 1:
        first -= 1
        last += 1
    return first, last


def field_shorthand(p):
    """Entry { level: level } -> Entry { level }"""
    for record in p.records:
        for name, value in record.attrs["fields"].items():
            if value.kind != "name" or value.value != name: continue
            first, last = grouped_token(p, value.token)
            if p.tokens[first - 1].text != ":" or p.tokens[first - 2].text != name or p.tokens[last + 1].text not in {",", "}"}: continue
            key, end = p.tokens[first - 2], p.tokens[last].end
            place = Place("field-shorthand", key.line, [(key.end, end, "")])
            if p.commented(key.end, end): place.refused = "a comment would be lost"
            yield place


def final_returns(p):
    """The bare return that ends an E!void function goes"""
    for fn in p.functions:
        returned = fn.attrs.get("return")
        if returned is None or returned.name != "error" or returned.elem != VOID or id(fn.children) not in p.by_body: continue
        statements = p.by_body[id(fn.children)][0][2]
        if not statements: continue
        final = statements[-1]
        if final.node.kind != "return" or final.node.children or p.tokens[final.first].text != "return": continue
        yield Place("final-return", p.tokens[final.first].line, [p.removal(final.first, final.last)])


def byte_strings(p):
    """view("literal") -> "literal", where []u8 is expected"""
    for node in p.calls:
        callee = node.children[0]
        if len(node.children) != 2 or callee.kind != "name" or callee.value != "view": continue
        literal = node.children[1]
        index = p.at.get(node.token.start)
        if literal.kind != "literal" or type(literal.value) is not str or index is None: continue
        if p.tokens[index - 1].text != "view" or p.tokens[index - 2].text == ".": continue
        close = p.match.get(index)
        if close is None or p.tokens[close + 1].text in {".", "["}: continue
        # The parser already found exactly one string literal. Keep its original
        # spelling and remove both its grouping and any trailing argument comma.
        if literal.token.kind != "string": continue
        start, end = p.tokens[index - 1].start, p.tokens[close].end
        place = Place("byte-strings", callee.token.line, [(start, literal.token.start, ""), (literal.token.end, end, "")])
        if p.commented(start, end): place.refused = "a comment would be lost"
        yield place


def repeated_values(p):
    """[4]i32 { 0, 0, 0, 0 } -> [4]i32 { repeat 0 }"""
    def plain(n):
        return n.kind == "literal" or n.kind == "prefix" and n.value == "-" and n.children[0].kind == "literal"
    for node in p.arrays:
        first = p.at.get(node.token.start)
        if len(node.children) < 3 or "repeat" in node.attrs or first is None or not all(map(plain, node.children)): continue
        # The brace after the array's type; the type itself holds none.
        while p.tokens[first].text != "{": first += 1
        last = p.match[first]
        values, value = [], []
        for t in p.tokens[first + 1:last]:
            if t.text == ",": values.append(value); value = []
            else: value.append(t.text)
        if value: values.append(value)
        if len(values) != len(node.children) or any(v != values[0] for v in values): continue
        start, end = p.tokens[first].end, p.tokens[last].start
        place = Place("repeat", node.token.line, [(start, end, " repeat " + "".join(values[0]) + " ")])
        if p.commented(start, end): place.refused = "a comment would be lost"
        yield place


def range_loops(p):
    """mut i = a, while i < b { ... i += 1 } -> for i in a..b { ... }"""
    from crank_lang.frontend.range_loops import continues_loop, may_change, untyped
    for _, close, statements in p.blocks:
        for at, (bind, loop) in enumerate(zip(statements, statements[1:])):
            if bind.node.kind != "bind" or not bind.node.attrs["mutable"] or loop.node.kind != "while": continue
            name, condition = bind.node.value, loop.node.children[0]
            if condition.kind != "binary" or condition.value != "<" or condition.children[0].kind != "name" or condition.children[0].value != name: continue
            entry = p.by_body.get(id(loop.node.attrs["body"]))
            if entry is None or not entry[0][2]: continue
            (first, _, inner), body = entry
            step = inner[-1].node
            if step.kind != "assign" or step.value != "+=" or step.children[0].kind != "name" or step.children[0].value != name: continue
            if step.children[1].kind != "literal" or step.children[1].value != 1: continue
            less = p.at[condition.token.start]
            while_token = p.at[loop.node.token.start]
            stop = bind.last - (p.tokens[bind.last].text == ";")
            equals = next(i for i in range(bind.first, stop) if p.tokens[i].text == "=")
            start = p.source[p.tokens[equals + 1].start:p.tokens[stop].end]
            end = p.source[p.tokens[less + 1].start:p.tokens[first - 1].end]
            place = Place("range-loops", loop.node.token.line, [
                p.removal(bind.first, bind.last),
                (p.tokens[while_token].start, p.tokens[first - 1].end, f"for {name} in {start}..{end}"),
                p.removal(inner[-1].first, inner[-1].last)])
            yield place
            rest = p.tokens[loop.last + 1:close]
            again = next((i for i, t in enumerate(rest) if t.kind == "id" and t.text == name), None)
            declared_type = bind.node.attrs["type"]
            if any(t.text == "catch" for t in p.tokens[equals:bind.last + 1]) or "\n" in start + end: place.refused = "its ends do not fit on one line"
            elif p.commented(p.tokens[equals].start, p.tokens[stop].end) or p.commented(p.tokens[while_token].start, p.tokens[first].start):
                place.refused = "a comment would be lost"
            elif continues_loop(body, loop.node.attrs.get("label")): place.refused = "continue skips the step of the while loop"
            elif any(may_change([n], name) for n in body[:-1]): place.refused = f"{name} changes in the body"
            elif again is not None and (again == 0 or rest[again - 1].text not in {"let", "mut", "for", ".", "|"}):
                place.refused = f"{name} is used after the loop"
            elif any(may_change(body[:-1], n.value) for n in nodes_of(condition.children[1]) if n.kind == "name"):
                place.refused = "the end changes in the body"
            elif untyped(bind.node.children[0]) and untyped(condition.children[1]) and declared_type != Ty("usize"):
                place.refused = "two literals count in usize"


def type_arguments(p, evidence):
    """map.len(i32, m) -> map.len(m), where the arguments give the types"""
    for start, count in sorted(evidence.explicit.items()):
        index = p.at.get(start)
        if index is None or p.tokens[index].text != "(" or p.tokens[index - 1].kind != "id": continue
        position, close, left = index + 1, p.match[index], count
        while position < close and left:
            if p.tokens[position].text == ",": left -= 1
            position = p.match.get(position, position) + 1
        if left or position >= close: continue
        place = Place("type-arguments", p.tokens[index].line, [(p.tokens[index].end, p.tokens[position].start, "")])
        if p.commented(p.tokens[index].end, p.tokens[position].start): place.refused = "a comment would be lost"
        yield place


def closure_types(p):
    """fn [](a: i32) -> bool { ... } -> fn (a) { ... }, where the callee's fn type gives the types"""
    for first, literal, body in p.closures:
        open_, edits = first + 1, []
        if p.tokens[open_].text == "[":
            captures, open_ = open_, p.match[open_] + 1
            if not literal.attrs["captures"]: edits.append((p.tokens[captures].start, p.tokens[open_].start, ""))
        close = p.match[open_]
        for param in literal.attrs["params"]:
            if param.attrs["type"] is None: continue
            name = p.at[param.token.start]
            after = name + 1
            while after < close and p.tokens[after].text != ",": after = p.match.get(after, after) + 1
            edits.append((p.tokens[name].end, p.tokens[after - 1].end, ""))
        if body > close + 1: edits.append((p.tokens[close].end, p.tokens[body - 1].end, ""))
        if not edits: continue
        place = Place("closure-types", p.tokens[first].line, edits)
        if any(p.commented(start, end) for start, end, _ in edits): place.refused = "a comment would be lost"
        yield place


def _view_call(node):
    return node.kind == "call" and len(node.children) == 2 and node.children[0].kind == "name" and node.children[0].value == "view"


def _named_place(node):
    """Whether node is a name or a field path of one: reading it calls nothing and cannot trap."""
    while node.kind == "member": node = node.children[0]
    return node.kind == "name"


def redundant_views(checker, calls):
    """The "(" of each view(place) that a checked call passes where the callee already asks for that slice,
    with the "(" of the call and the checker's name of the callee.

    All of these hold for every checked copy of the call: the callee is a
    declared function without comptime parameters, so no type is inferred from
    the argument, and not a closure the checker put in place of a function
    value; the parameter is a read-only []T; the place is a name or a field
    path whose type is an array, buffer or slice of exactly T; and the result
    is void or a plain value, with or without an error, so no borrow of the
    argument outlives the call."""
    kept, dropped = {}, set()
    for node in calls:
        views = [(at, arg) for at, arg in enumerate(node.children[1:]) if _view_call(arg)]
        if not views: continue
        callee = checker.functions.get(node.children[0].value) if node.children[0].kind == "name" else None
        params = callee.attrs["params"] if callee is not None else []
        result = callee.attrs.get("return") if callee is not None else None
        if result is not None and result.name == "error": result = result.elem
        sound = (callee is not None and "closure" not in callee.attrs and len(params) == len(node.children) - 1
                 and not any(q.attrs["comptime"] for q in params)
                 and (result is None or result == VOID or checker.plain_value(result)))
        for at, arg in views:
            start = arg.token.start
            wanted = params[at].attrs["type"] if sound else None
            got = arg.children[1].attrs.get("resolved")
            if (sound and not params[at].attrs["mutable"] and wanted.name == "slice" and _named_place(arg.children[1])
                    and got is not None and got.name in {"array", "buffer", "slice"} and got.elem == wanted.elem
                    and arg.attrs.get("resolved") == wanted and kept.get(start, (node.token.start, callee.value)) == (node.token.start, callee.value)):
                kept[start] = node.token.start, callee.value
            else: dropped.add(start)
    return {start: found for start, found in kept.items() if start not in dropped}


def view_arguments(p, evidence):
    """total(view(items)) -> total(items), where a read-only []T parameter already borrows the named array, buffer or slice"""
    for start, (call, callee) in sorted(evidence.views.items()):
        index, outer = p.at.get(start), p.at.get(call)
        if index is None or outer is None or p.tokens[index].text != "(" or p.tokens[index - 1].text != "view": continue
        # The call names the function it declares, bundled modules included: a function value or a
        # specialized copy has another name.
        written = p.tokens[outer - 1]
        if written.kind != "id" or not re.fullmatch(r"(m\d+__)?" + re.escape(written.text), callee): continue
        close = p.match.get(index)
        # The view is one whole argument: not mut view(...), not view(...)[a..b] and not a member of it.
        if close is None or p.tokens[index - 2].text not in {"(", ","} or p.tokens[close + 1].text not in {",", ")"}: continue
        # Keep grouping within the checked place, but drop the view call's optional trailing comma.
        last = close - 2 if p.tokens[close - 1].text == "," else close - 1
        if any(t.kind != "id" and t.text not in {".", "(", ")"} for t in p.tokens[index + 1:last + 1]): continue
        name = p.tokens[index - 1]
        place = Place("view-arguments", name.line, [(name.start, p.tokens[index + 1].start, ""), (p.tokens[last].end, p.tokens[close].end, "")])
        if p.commented(name.start, p.tokens[close].end): place.refused = "a comment would be lost"
        yield place


# In the order they run: no rule makes a new place for one before it.
SYNTAX_RULES = {"catch-exit": leaving_handlers, "field-shorthand": field_shorthand,
                "final-return": final_returns, "byte-strings": byte_strings, "repeat": repeated_values, "range-loops": range_loops}
RULES = {**SYNTAX_RULES, "type-arguments": type_arguments, "closure-types": closure_types, "view-arguments": view_arguments}
# Whether a place qualifies is the checker's answer, so one it rejects was never a place.
TYPED_RULES = frozenset({"byte-strings", "type-arguments", "closure-types", "view-arguments"})
# These read the checker's Evidence for the file as it is, so each runs alone and is not part of syntax.
EVIDENCE_RULES = frozenset({"type-arguments", "view-arguments"})
