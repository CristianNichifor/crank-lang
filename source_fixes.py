"""crank fix RULE: named rewrites of old spellings, each proven to keep the emitted code.

A rule reads the parser's tokens and tree and proposes places. All places of a
file are applied together and the result is compiled again: the emitted C and
Direct Wasm must equal those of the original, source positions left out. When
they do not, places are tried in halves until the ones that change the code are
found; those stay as they were and are reported (E816). A function that this
file never instantiates has no emitted code, so its checked tree must be equal
instead. Nothing is written until a whole file has passed.
"""
from dataclasses import dataclass, field
import difflib
from pathlib import Path
import re

from error_handlers import nodes_of
from fix_imports import Refusal, source_files
from fix_rules import RULES, SYNTAX_RULES, TYPED_RULES, SpanParser, type_arguments
from frontend import Fault, Node, Token


def apply(text, places):
    """The text after the places' edits, and for each place the offset where it now begins."""
    edits = sorted((start, end, new, number) for number, place in enumerate(places) for start, end, new in place.edits)
    out, cursor, size, begins = [], 0, 0, {}
    for start, end, new, number in edits:
        if start < cursor: raise Refusal("overlapping rewrites")
        out += [text[cursor:start], new]
        size += start - cursor
        begins.setdefault(number, []).append(size)
        size += len(new)
        cursor = end
    out.append(text[cursor:])
    return "".join(out), begins


def line_numbers(text, places, numbers):
    """For each line after the places' edits, the number its line of text has in numbers."""
    result, cursor, line, pending = [], 0, 0, numbers[0]
    for start, end, new in sorted(edit for place in places for edit in place.edits):
        for _ in range(text.count("\n", cursor, start)):
            result.append(pending); line += 1; pending = numbers[line]
        line += text.count("\n", start, end)
        if text[start - 1:start] in {"", "\n"}: pending = numbers[line]
        cursor = end
    for _ in range(text.count("\n", cursor)):
        result.append(pending); line += 1; pending = numbers[line]
    return [*result, pending]


_LOCAL = re.compile(r"\bu_(?!function_)\w+_\d+\b")


def comparable_c(source):
    """Emitted C with locals numbered in order of appearance, per function, and without blocks
    that only open a scope: every local has its own name, so such a block changes nothing."""
    names, out, scopes = {}, [], []
    for line in source.splitlines():
        if line == "}": names = {}
        text = _LOCAL.sub(lambda m: names.setdefault(m[0], f"u_{len(names)}"), line.strip())
        if not text: continue
        if text == "{":
            bare = bool(out) and out[-1][-1] in ";{}" and line != "{"
            scopes.append(bare)
            if bare: continue
        elif text.startswith("}"):
            if scopes and scopes.pop() and text == "}": continue
            if text.endswith("{"): scopes.append(False)
        elif text.endswith("{"): scopes.append(False)
        out.append(text)
    return "\n".join(out)


_PLACED = re.compile(r"(@catch_|@caught_|__start_|__end_)\d+(_\d+)?")


def shape(value):
    """A checked tree without tokens, which hold the source positions."""
    if isinstance(value, Node):
        # "repeat" only records the spelling of an array whose elements are all there.
        attrs = {k: shape(v) for k, v in value.attrs.items() if not isinstance(v, Token) and not (k == "repeat" and v is True)}
        return (value.kind, shape(value.value), tuple(map(shape, value.children)), tuple(sorted(attrs.items(), key=lambda kv: kv[0])))
    if isinstance(value, (list, tuple)): return tuple(map(shape, value))
    if isinstance(value, dict): return tuple((shape(k), shape(v)) for k, v in value.items())
    if isinstance(value, (set, frozenset)): return tuple(sorted(map(repr, value)))
    if isinstance(value, str): return _PLACED.sub(r"\1", value)
    return repr(value)


@dataclass
class Evidence:
    """What compiling one text of a file gives."""
    fault: object = None        # the first diagnostic, when it does not compile
    faults: list = field(default_factory=list)
    c: object = None
    direct: object = None
    emitted: set = field(default_factory=set)     # numbers of the declarations with emitted code
    shapes: dict = field(default_factory=dict)    # number of a declaration -> its checked trees
    explicit: dict = field(default_factory=dict)  # "(" of a call -> how many comptime arguments it writes


def compile_text(path, text, *, with_types=False, imported=False):
    """Compile text as the file at path, without writing it, and collect the Evidence.

    imported compiles it as a module of an empty program: some modules export
    what the root file of a program may not."""
    from backend import CBackend
    from direct_wasm import DirectWasmBackend
    from modules import ModuleLoader
    path = Path(path).resolve()
    found = Evidence()

    class Loader(ModuleLoader):
        def read_source(self, wanted): return text if Path(wanted).resolve() == path else super().read_source(wanted)
        def visit(self, wanted, *args, entry=False, **options):
            if not (entry and imported): return super().visit(wanted, *args, entry=entry, **options)
            root = path.with_name("@root.crk")
            self.inline_sources[root] = ""
            found = super().visit(root, entry=True)
            super().visit(path)
            return found

    class Direct(DirectWasmBackend):
        def trap(self, node, code, message): return super().trap(None, code, message)

    def own(node):
        return not node.token.file or Path(node.token.file).resolve() == path

    parser = SpanParser(text, path)
    parser.finish()

    def number(node): return parser.declaration(node.token.start)

    try:
        program, checker, diagnostics, _ = Loader().load(path)
    except Fault as fault:
        diagnostics = [fault.diagnostic]
    if diagnostics:
        found.fault, found.faults = diagnostics[0], [d for d in diagnostics if not d.token.file or Path(d.token.file).resolve() == path]
        return found
    bodies = [*checker.functions.values(), *(n for n in checker.program.children if n.kind == "test")]
    for node in filter(own, bodies):
        found.shapes.setdefault(number(node), []).append(shape(node))
    for i, (_, _, node) in enumerate(parser.declarations):
        if i not in found.shapes: found.shapes[i] = [shape(node)]
    if with_types:
        inferred = {token.start for token, _ in checker.inferred_calls if not token.file or Path(token.file).resolve() == path}
        for node in nodes_of([n for n in bodies if own(n)]):
            if node.kind != "call" or node.children[0].kind != "name" or node.token.start in inferred or not own(node): continue
            callee = checker.functions.get(node.children[0].value)
            count = sum(q.attrs["comptime"] for q in callee.attrs["params"]) if callee is not None else 0
            if count and len(node.children) - 1 == len(callee.attrs["params"]) > count: found.explicit[node.token.start] = count
    checker.program_only = True
    try:
        emitter = CBackend(checker)
        emitter.report_traps()
        emitter.source_site = lambda: '"SITE"'
        source, manifest = emitter.generate()
        found.c = comparable_c(source), repr(manifest)
        found.emitted = {number(fn) for fn in emitter.ir.functions.values() if own(fn)}
    except (Fault, ValueError) as error:
        found.c = outcome(error)
    found.direct = []
    for inline in (True, False):  # inlining also removes functions that nothing calls, such as a library's
        try:
            emitter = Direct(checker, inline_calls=inline)
            emitter.trap_reports = True
            binary, manifest = emitter.generate()
            found.direct.append((bytes(binary), repr(manifest)))
        except (Fault, ValueError) as error:
            found.direct.append(outcome(error))
    return found


def outcome(error):
    return (error.diagnostic.code, error.diagnostic.message) if isinstance(error, Fault) else (type(error).__name__, str(error))


class FileFix:
    """The rewrite of one file by some rules."""

    def __init__(self, path, rules):
        self.path, self.rules = Path(path), rules
        self.source = self.text = self.path.read_text()
        self.done, self.refused = [], []    # Place, with the line numbers of the original file
        self.differed = False               # whether some place changed the emitted code
        self.original = None
        self.imported = False

    def compile(self, text, **options):
        return compile_text(self.path, text, imported=self.imported, **options)

    def compile_original(self):
        self.original = self.compile(self.source)
        if self.original.fault is not None:
            self.imported = True
            as_module = self.compile(self.source)
            if as_module.fault is None: self.original = as_module
            else: self.imported = False

    def places(self, rule, text, numbers):
        parser = SpanParser(text, self.path)
        parser.finish()
        if rule == "type-arguments": found = list(type_arguments(parser, self.compile(text, with_types=True)))
        else: found = list(RULES[rule](parser))
        for place in found: place.line = numbers[place.line - 1]
        return [p for p in found if not p.refused], [p for p in found if p.refused]

    def trouble(self, text, places):
        """None when text with the places applied keeps its meaning, else (reason, the places to blame or None)."""
        try:
            rewritten, begins = apply(text, places)
            found = self.compile(rewritten)
        except Refusal as refusal: return str(refusal), None
        if found.fault is not None:
            # An error at a place blames it. Others may only follow from an earlier
            # error, so without one at a place the first blames the nearest on its line.
            blamed, nearest = [], []
            for fault in found.faults:
                near = [(abs(at - fault.token.start), i) for i, offsets in begins.items() for at in offsets
                        if rewritten.count("\n", 0, at) + 1 == fault.token.line]
                if near: (blamed if min(near)[0] < 2 else nearest).append(places[min(near)[1]])
            blamed = blamed or nearest[:1]
            return f"{found.fault.code}: {found.fault.message}", blamed or None
        parser = SpanParser(rewritten, self.path)
        parser.finish()
        alone = set()
        for place, offsets in begins.items():
            for i in {parser.declaration(offset) for offset in offsets}:
                if i not in found.emitted and found.shapes.get(i) != self.original.shapes.get(i): alone.add(place)
        if alone: return "nothing here instantiates this function, so there is no emitted code to compare", [places[i] for i in alone]
        for name, ours, theirs in (("C", found.c, self.original.c), ("Direct Wasm", found.direct, self.original.direct)):
            if ours != theirs: return f"the emitted {name} would change", None
        return None

    def settle(self, text, places):
        """Apply every place that keeps the meaning; refuse the others."""
        good = []

        def attempt(candidates):
            while candidates:
                problem = self.trouble(text, good + candidates)
                if problem is None: good.extend(candidates); return
                reason, blamed = problem
                blamed = [p for p in blamed or () if any(p is c for c in candidates)]
                if blamed:
                    for place in blamed: self.refuse(place, reason)
                    candidates = [c for c in candidates if not any(c is p for p in blamed)]
                elif len(candidates) == 1: self.refuse(candidates[0], reason); return
                else:
                    half = len(candidates) // 2
                    attempt(candidates[:half])
                    candidates = candidates[half:]
        attempt(places)
        self.done += good
        return good

    def refuse(self, place, reason):
        emitted = reason.startswith("the emitted")
        self.differed |= emitted
        place.refused = reason
        if place.rule not in TYPED_RULES or not re.match(r"[A-Z]\d{3}: ", reason): self.refused.append(place)

    def run(self):
        """Work out the new text; raises Refusal for a file that does not compile."""
        together, found, pending = self.source, [], []
        numbers = whole = list(range(1, self.source.count("\n") + 2))
        if "type-arguments" in self.rules: self.compile_original()
        try:
            for rule in self.rules:
                places, refused = self.places(rule, together, numbers)
                found += places; pending += refused
                numbers = line_numbers(together, places, numbers)
                together = apply(together, places)[0]
        except Refusal:
            if not found: raise
            together = None
        if not found:
            self.refused = pending
            return self
        if self.original is None: self.compile_original()
        if self.original.fault is not None:
            raise Refusal(f"does not compile ({self.original.fault.code}: {self.original.fault.message})")
        if together is not None and self.same(together):
            self.text, self.done, self.refused = together, found, pending
        else:
            numbers = whole
            for rule in self.rules:
                places, refused = self.places(rule, self.text, numbers)
                self.refused += refused
                good = self.settle(self.text, places)
                numbers = line_numbers(self.text, good, numbers)
                self.text = apply(self.text, good)[0]
        for found in (self.done, self.refused): found.sort(key=lambda p: p.line)
        if self.text != self.source:
            from source_formatter import format_source, significant
            formatted = format_source(self.text)
            if formatted is None or significant(formatted) != significant(self.text): raise Refusal("the rewritten file cannot be formatted")
            self.text = formatted
        return self

    def same(self, text):
        """Whether the whole text means what the original did."""
        try: found = self.compile(text)
        except Refusal: return False
        return (found.fault is None and found.c == self.original.c and found.direct == self.original.direct
                and all(i in found.emitted or found.shapes.get(i) == shapes for i, shapes in self.original.shapes.items()))


def chosen_rules(name):
    if name == "syntax": return list(SYNTAX_RULES)
    if name in RULES: return [name]
    raise ValueError(f"unknown rule {name}; crank fix --list shows the rules")


def list_rules(out=print):
    out('imports          import core.text.{len} -> import "core:text" (E806); also crank fix-imports')
    out("method-calls     value.method(x) -> method(value, x) (E808), after imports")
    out("syntax           the rules below up to range-loops, in this order")
    for name, rule in RULES.items(): out(f"{name:<16} {' '.join(rule.__doc__.split())}")
    return 0


def fix(rule, paths, *, check=False, diff=False, out=print):
    """Run a rule over files and directories. Exit status: 0 done, 1 places to change (--check), 2 a file was refused."""
    rules = chosen_rules(rule)
    files = source_files(paths)
    changed = places = left = failed = 0
    for file in files:
        try: result = FileFix(file, rules).run()
        except (Refusal, OSError, UnicodeDecodeError) as error:
            failed += 1
            out(f"refused: {file}: {error}; file left unchanged")
            continue
        for place in result.refused: out(f"{file}:{place.line}: E816 {place.rule}: left unchanged, {place.refused}")
        left += len(result.refused)
        if not result.done: continue
        changed += 1; places += len(result.done)
        if check:
            for place in result.done: out(f"{file}:{place.line}: {place.rule}")
        if diff:
            out("".join(difflib.unified_diff(result.source.splitlines(True), result.text.splitlines(True), str(file), str(file))), end="")
        if not check and not diff:
            result.path.write_text(result.text)
            out(f"rewritten: {file} ({len(result.done)} places)")
    verb = "rewritten" if not check and not diff else "to rewrite"
    out(f"{len(files)} file(s): {places} place(s) in {changed} {verb}, {left} left unchanged (E816), {failed} refused")
    return 2 if failed else 1 if check and changed else 0
