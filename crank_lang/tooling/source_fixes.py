"""crank fix RULE: named rewrites of old spellings, each proven to keep the emitted code.

A rule reads the parser's tokens and tree and proposes places. All places of a
file are applied together and the result is compiled again: the emitted C and
Direct Wasm must equal those of the original, source positions left out. When
they do not, the functions whose C differs hold the places at fault. Each such
function tries its places in halves, all of them in the same compilations;
those that change the code stay as they were and are reported (E816). A function
that this file never instantiates has no emitted code, so its checked tree must
be equal instead. Nothing is written until the whole file has passed as it will
be written.
"""
from dataclasses import dataclass, field
import difflib
import io
import os
from functools import cached_property
from pathlib import Path
import re

from crank_lang.frontend.error_handlers import nodes_of
from crank_lang.tooling.fix_rules import EVIDENCE_RULES, RULES, Refusal, SYNTAX_RULES, TYPED_RULES, SpanParser, redundant_views
from crank_lang.frontend.frontend import Fault, Node, Token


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


def moved(offset, places):
    """Where an offset of the text before the places' edits is after them."""
    shift = 0
    for start, end, new in (edit for place in places for edit in place.edits):
        if end <= offset and start < offset: shift += len(new) - (end - start)
        elif start < offset: shift -= offset - start
    return offset + shift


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
    """Emitted C in pieces that end with a function, as (its signature, the piece), with locals
    numbered in order of appearance, per function, and without blocks that only open a scope:
    every local has its own name, so such a block changes nothing."""
    names, out, scopes, pieces, signature = {}, [], [], [], 0
    for line in source.splitlines():
        text = _LOCAL.sub(lambda m: names.setdefault(m[0], f"u_{len(names)}"), line.strip())
        if not text: continue
        if line == "{": signature = len(out) - 1
        if text == "{":
            bare = bool(out) and out[-1][-1] in ";{}" and line != "{"
            scopes.append(bare)
            if bare: continue
        elif text.startswith("}"):
            if scopes and scopes.pop() and text == "}": continue
            if text.endswith("{"): scopes.append(False)
        elif text.endswith("{"): scopes.append(False)
        out.append(text)
        if line == "}":
            pieces.append((out[signature], "\n".join(out[:signature]), "\n".join(out[signature:])))
            names, out, signature = {}, [], 0
    return [*pieces, ("", "\n".join(out), "")]


NO_CODE = "nothing here instantiates this function, so there is no emitted code to compare"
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
    functions: dict = field(default_factory=dict) # number of a declaration -> the C of its functions
    emitted: set = field(default_factory=set)     # numbers of the declarations with emitted code
    shapes: dict = field(default_factory=dict)    # number of a declaration -> its checked trees
    explicit: dict = field(default_factory=dict)  # "(" of a call -> how many comptime arguments it writes
    views: dict = field(default_factory=dict)     # "(" of each view(place) argument that a []T parameter makes redundant -> its call and callee
    emit_direct: object = None

    @cached_property
    def direct(self):
        """Emitted only when asked for: a difference in C already decides."""
        return self.emit_direct()


def compile_text(path, text, *, imported=False):
    """Compile text as the file at path, without writing it, and collect the Evidence.

    imported compiles it as a module of an empty program: some modules export
    what the root file of a program may not."""
    from crank_lang.backends.c.backend import CBackend
    from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
    from crank_lang.frontend.modules import ModuleLoader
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
        def place(self, fn): return "SITE"  # a debug module says where each function starts, which a rewrite moves

    def own(node):
        return not node.token.file or Path(node.token.file).resolve() == path

    parser = SpanParser(text, path)
    parser.finish()

    def number(node): return parser.declaration(node.token.start)

    try:
        program, checker, diagnostics, _ = Loader().load(path)
    except Fault as fault:
        diagnostics = fault.diagnostics
    if diagnostics:
        found.fault, found.faults = diagnostics[0], [d for d in diagnostics if not d.token.file or Path(d.token.file).resolve() == path]
        return found
    bodies = [*checker.functions.values(), *(n for n in checker.program.children if n.kind == "test")]
    for node in filter(own, bodies):
        found.shapes.setdefault(number(node), []).append(shape(node))
    for i, (_, _, node) in enumerate(parser.declarations):
        if i not in found.shapes: found.shapes[i] = [shape(node)]
    inferred = {token.start for token, _ in checker.inferred_calls if not token.file or Path(token.file).resolve() == path}
    for node in nodes_of([n for n in bodies if own(n)]):
        if node.kind != "call" or node.children[0].kind != "name" or node.token.start in inferred or not own(node): continue
        callee = checker.functions.get(node.children[0].value)
        count = sum(q.attrs["comptime"] for q in callee.attrs["params"]) if callee is not None else 0
        if count and len(node.children) - 1 == len(callee.attrs["params"]) > count: found.explicit[node.token.start] = count
    found.views = redundant_views(checker, [node for node in nodes_of([n for n in bodies if own(n)]) if node.kind == "call" and own(node)])
    checker.program_only = True
    try:
        emitter = CBackend(checker, whole=True)
        emitter.report_traps()
        emitter.source_site = lambda: '"SITE"'
        source, manifest = emitter.generate()
        pieces = comparable_c(source)
        found.c = pieces, repr(manifest)
        symbols = {emitter.function_symbols[name]: number(fn) for name, fn in emitter.ir.functions.items() if own(fn)}
        found.emitted = set(symbols.values())
        for signature, _, body in pieces:
            holder = next((symbols[word] for word in re.findall(r"(\w+)\(", signature) if word in symbols), None)
            if holder is not None: found.functions.setdefault(holder, []).append(body)
    except (Fault, ValueError) as error:
        found.c = outcome(error)

    def emit_direct():
        results = []
        for inline in (True, False):  # inlining also removes functions that nothing calls, such as a library's
            try:
                emitter = Direct(checker, inline_calls=inline, whole=True)
                emitter.trap_reports = True
                binary, manifest = emitter.generate()
                results.append((bytes(binary), repr(manifest)))
            except (Fault, ValueError) as error:
                results.append(outcome(error))
        return results
    found.emit_direct = emit_direct
    return found


def outcome(error):
    return (error.diagnostic.code, error.diagnostic.message) if isinstance(error, Fault) else (type(error).__name__, str(error))


@dataclass
class Trial:
    """The file with every place applied but the excluded ones, rule after rule."""
    text: str
    places: dict = field(default_factory=dict)   # key (rule, number among its places) -> Place
    offsets: dict = field(default_factory=dict)  # key of an applied place -> where its edits begin
    refused: list = field(default_factory=list)  # places a rule refuses itself


class Search:
    """Finds which places of one declaration change its code, one answer per compilation."""

    def __init__(self, keys):
        # Loops are the likely cause, so each is tried alone, after everything else together.
        self.waiting = self.apart(keys, "range-loops")
        self.trial = self.waiting.pop()

    @staticmethod
    def apart(keys, rule):
        others = [key for key in keys if key[0] != rule]
        return [[key] for key in keys if key[0] == rule] + ([others] if others else [])

    @property
    def held(self): return {key for keys in self.waiting for key in keys}

    def answer(self, same):
        """Take in whether the code stayed the same; returns the place that changes it, once it is alone."""
        if not same and len(self.trial) > 1:
            half = len(self.trial) // 2
            self.waiting.append(self.trial[half:])
            self.trial = self.trial[:half]
            return None
        culprit = self.trial[0] if self.trial and not same else None
        if culprit is not None:
            # Where one place of a rule changes the code, its others are likely to.
            self.waiting = [part for keys in self.waiting for part in self.apart(keys, culprit[0])]
        self.trial = self.waiting.pop() if self.waiting else []
        return culprit


class FileFix:
    """The rewrite of one file by some rules."""

    def __init__(self, path, rules):
        self.path, self.rules = Path(path), rules
        self.original_bytes = self.path.read_bytes()
        with io.TextIOWrapper(io.BytesIO(self.original_bytes)) as stream:
            self.source = self.text = stream.read()
            self.encoding = stream.encoding
            self.newline = stream.newlines if isinstance(stream.newlines, str) else os.linesep
        self.done, self.refused = [], []    # Place, with the line numbers of the original file
        self.differed = False               # whether some place changed the emitted code
        self.original = None
        self.imported = False
        self.reasons = {}                   # key of a refused place -> why
        self.last = None, None              # the text compiled last and its Evidence

    def write(self):
        """Check the verified snapshot on the same handle used for the rewrite."""
        replacement = self.text.replace("\n", self.newline).encode(self.encoding)
        with self.path.open("r+b") as target:
            if target.read() != self.original_bytes:
                raise Refusal("source changed during verification, rerun crank fix on the current file")
            target.seek(0)
            target.write(replacement)
            target.truncate()

    def compile(self, text):
        if self.last[0] != text: self.last = text, compile_text(self.path, text, imported=self.imported)
        return self.last[1]

    def compile_original(self):
        self.original = self.compile(self.source)
        if self.original.fault is not None:
            as_module = compile_text(self.path, self.source, imported=True)
            if as_module.fault is None: self.original, self.imported = as_module, True

    def places(self, rule, text, numbers):
        parser = SpanParser(text, self.path)
        parser.finish()
        found = list(RULES[rule](parser, self.original) if rule in EVIDENCE_RULES else RULES[rule](parser))
        for place in found: place.line = numbers[place.line - 1]
        return [p for p in found if not p.refused], [p for p in found if p.refused]

    def apply(self, excluded=frozenset()):
        trial = Trial(self.source)
        numbers = list(range(1, self.source.count("\n") + 2))
        for rule in self.rules:
            places, refused = self.places(rule, trial.text, numbers)
            trial.refused += refused
            found = {(rule, i): place for i, place in enumerate(places)}
            trial.places.update(found)
            keys = [key for key in found if key not in excluded]
            used = [found[key] for key in keys]
            numbers = line_numbers(trial.text, used, numbers)
            trial.offsets = {key: [moved(at, used) for at in offsets] for key, offsets in trial.offsets.items()}
            trial.text, begins = apply(trial.text, used)
            trial.offsets.update((keys[i], offsets) for i, offsets in begins.items())
        return trial

    def blamed(self, trial, faults):
        """The places at fault when a trial does not compile."""
        at_place, nearest = [], []
        for fault in faults:
            near = [(abs(at - fault.token.start), key) for key, offsets in trial.offsets.items() for at in offsets
                    if trial.text.count("\n", 0, at) + 1 == fault.token.line]
            # An error at a place blames it. Others may only follow from an earlier
            # error, so without one at a place the first blames the nearest on its line.
            if near: (at_place if min(near)[0] < 2 else nearest).append(min(near)[1])
        return at_place or nearest[:1]

    def changes(self, trial, found):
        """The declarations whose places changed their code, or their checked tree where there is no code, each with the reason."""
        parser = SpanParser(trial.text, self.path)
        parser.finish()
        self.holders = {key: {parser.declaration(at) for at in offsets} for key, offsets in trial.offsets.items()}
        reasons = {}
        for i in set().union(*self.holders.values()):
            if i not in found.emitted:
                if found.shapes.get(i) != self.original.shapes.get(i): reasons[i] = NO_CODE
            elif found.functions.get(i) != self.original.functions.get(i): reasons[i] = "the emitted C would change"
        return reasons

    def trouble(self, trial):
        """None when the trial as a whole keeps the meaning of the file, else why not."""
        try: found = self.compile(trial.text)
        except Refusal as refusal: return str(refusal)
        if found.fault is not None: return f"{found.fault.code}: {found.fault.message}"
        if found.c != self.original.c: return "the emitted C would change"
        if NO_CODE in self.changes(trial, found).values(): return NO_CODE
        if found.direct != self.original.direct: return "the emitted Direct Wasm would change"
        return None

    def narrow(self):
        """Refuse the places that the compiler, or the code or tree of their declaration, shows to be at fault."""
        searches = {}
        while True:
            trial = self.apply(self.reasons.keys() | {key for search in searches.values() for key in search.held})
            found = self.compile(trial.text)
            if found.fault is not None:
                blamed = self.blamed(trial, found.faults)
                if not blamed: return
                reason = f"{found.fault.code}: {found.fault.message}"
                self.reasons.update(dict.fromkeys(blamed, reason))
                # Each search goes on with what is left of its trial.
                for search in searches.values(): search.trial = [key for key in search.trial if key not in self.reasons]
                continue
            changed, untried = self.changes(trial, found), set()
            for i in changed.keys() - searches.keys():
                searches[i] = Search([key for key, holders in self.holders.items() if i in holders])
                if searches[i].waiting: untried.add(i)  # this compilation tried its places together
            for i, search in searches.items():
                culprit = None if i in untried else search.answer(i not in changed)
                if culprit is not None: self.reasons[culprit] = changed[i]
            if not any(search.trial for search in searches.values()): return

    def halve(self, keys, rest):
        """Refuse places until the whole passes, where narrow cannot tell which are at fault."""
        reason = self.trouble(self.apply(self.reasons.keys() | rest))
        if reason is None: return
        if len(keys) == 1:
            self.reasons[keys[0]] = reason
            return
        half = len(keys) // 2
        self.halve(keys[:half], rest | set(keys[half:]))
        self.halve(keys[half:], rest)

    def run(self):
        """Work out the new text; raises Refusal for a file that does not compile."""
        if EVIDENCE_RULES.intersection(self.rules): self.compile_original()
        trial = self.apply()
        if trial.places:
            if self.original is None: self.compile_original()
            if self.original.fault is not None:
                raise Refusal(f"does not compile ({self.original.fault.code}: {self.original.fault.message})")
            if self.trouble(trial) is not None:
                try: self.narrow()
                except Refusal: pass
                trial = self.apply(self.reasons)
                if trial.offsets: self.halve(list(trial.offsets), frozenset())
                trial = self.apply(self.reasons)
                reason = self.trouble(trial) if trial.offsets else None
                if reason is not None: raise Refusal(f"the places left do not pass together: {reason}")
        for key, reason in self.reasons.items():
            place = trial.places[key]
            place.refused = reason
            emitted = reason.startswith("the emitted")
            self.differed |= emitted
            # What the checker rejects under a typed rule was never a place.
            if place.rule not in TYPED_RULES or not re.match(r"[A-Z]\d{3}: ", reason): trial.refused.append(place)
        self.text = trial.text
        self.done = sorted((trial.places[key] for key in trial.offsets), key=lambda p: p.line)
        self.refused = sorted(trial.refused, key=lambda p: p.line)
        if self.text != self.source:
            from crank_lang.tooling.source_formatter import format_source, significant
            formatted = format_source(self.text)
            if formatted is None or significant(formatted) != significant(self.text): raise Refusal("the rewritten file cannot be formatted")
            self.text = formatted
        return self


def chosen_rules(name):
    if name == "syntax": return list(SYNTAX_RULES)
    if name in RULES: return [name]
    raise ValueError(f"unknown rule {name}; crank fix --list shows the rules")


def list_rules(out=print):
    out("permissions      write the [permissions] table that the given entry files need into crank.toml; an existing table stays")
    out("syntax           the rules below up to range-loops, in this order")
    for name, rule in RULES.items(): out(f"{name:<16} {' '.join(rule.__doc__.split())}")
    return 0


def source_files(paths):
    """The .crk files under paths, by default under the current directory."""
    files = []
    for item in paths or ["."]:
        item = Path(item)
        files.extend(sorted(item.rglob("*.crk")) if item.is_dir() else [item])
    return files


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
        if not check and not diff:
            try: result.write()
            except (Refusal, OSError, UnicodeEncodeError) as error:
                failed += 1
                out(f"refused: {file}: {error}")
                continue
            out(f"rewritten: {file} ({len(result.done)} places)")
        changed += 1; places += len(result.done)
        if check:
            for place in result.done: out(f"{file}:{place.line}: {place.rule}")
        if diff:
            out("".join(difflib.unified_diff(result.source.splitlines(True), result.text.splitlines(True), str(file), str(file))), end="")
    verb = "rewritten" if not check and not diff else "to rewrite"
    out(f"{len(files)} file(s): {places} place(s) in {changed} {verb}, {left} left unchanged (E816), {failed} refused")
    return 2 if failed else 1 if check and changed else 0
