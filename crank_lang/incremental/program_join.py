"""Join the lowered modules of a store into the program that a clean build lowers.

docs/design/private-edit-design.md, section 3 and slice 3. Off by default: keep(store) turns it on for one store.

A kept module holds the ProgramIR of its unit. join() reads those and never writes into them: it
takes each function from one module, in the order of a clean build, and joins the facts. It does
not walk a function body. What it cannot join raises Unsupported with a reason that COUNTS holds, and
the caller compiles the program the ordinary way: lowered_program() answers None then.

For modules to be joined without renaming inside bodies, a kept module is lowered with
- copies of generic functions, closures and types numbered by a digest of their identity (generic_data.CONTENT_NAMES),
- bindings numbered from a base of the module (liveness first=),
- the place of what the compiler makes once for a program (frontend.made_token), which is in the entry,
- the arena provenance pass on or off as the whole program has it (arena_provenance.ALWAYS).
The last two are facts of the program that the store remembers. When one changes, every module is
lowered again. Before the first check of a store the texts give a first answer about the arena pass.

A module that holds a copy of a generic declaration of another file holds the places of that text, which
no interface has: it is lowered again when that declaration moves (Keeping.started).

A session that stays alive answers each request inside session_request(), which keeps cyclic collection
out of the answer as the `crank` command does for a check, and collects afterwards (collect_after_request).

difference() is the check: the joined program against a clean one, after renaming numbered names.
verify() raises a compiler error that names the module and the part.
"""
from collections import Counter, deque
from contextlib import contextmanager
import gc
import re

from crank_lang.frontend import generic_data
from crank_lang.frontend.frontend import Node, StaticTable, Token, Ty, entry_place
from crank_lang.ir.ir import ProgramIR
from crank_lang.ir.stable_names import StableNames
from crank_lang.semantics import arena_provenance
from crank_lang.semantics.affine import Affine
from crank_lang.semantics.task_loans import task_marks

ORDER = Counter()  # comparisons in which only the order of made functions or of copies of generic types differed
COUNTS = Counter()  # reasons for which a program was not joined; "joined", "lowered" and "lowered again: ..."
_DECLARED = {"fn", "foreign_allocator", "type", "context", "enum"}  # what ModuleLoader.visit marks as not exported


class Unsupported(Exception):
    """Why these modules cannot be joined; the ordinary path compiles the program."""

    def __init__(self, reason):
        super().__init__(reason)
        COUNTS[reason] += 1


class _Again(Exception):
    """A fact of the program is not the one that the modules were lowered under."""


class Kept:
    """What join() reads of one module. Made once, when the module is lowered."""
    __slots__ = ("ir", "own", "made", "tests", "instances", "needs_provenance", "ends", "marks", "copied", "places", "spans", "selection")

    def __init__(self, ir, number, provenance, checker, path, store):
        self.ir = ir
        self.own, self.made, self.tests, self.instances = [], [], [], {}
        imported, tests = ir.imported, {test.value for test in ir.tests}
        # Collect copy positions during classification. Imported declarations
        # can witness the arena pass, but their bodies belong to another unit.
        copies = []
        # A forced arena pass marks every function. Defer that unit's own
        # answer to _needed(), which can stop after its first witness.
        self.needs_provenance = None if provenance else False
        for name, function in ir.functions.items():
            attrs = function.attrs
            if self.needs_provenance is False and "allocator_effects" in attrs: self.needs_provenance = True
            if name in imported: continue
            if "compiler_helper" not in attrs: copies.append(function.token)
            if "specialization_identity" in attrs: self.instances[name] = function
            elif "test_name" in attrs or name in tests or name.startswith("__test_"): self.tests.append(name)
            elif attrs.get("module_id") == number and "compiler_helper" not in attrs: self.own.append(name)
            else: self.made.append(name)
        # The bindings of a function follow each other, so each one ends where the next one starts.
        starts = list(ir.binding_starts.items())
        last = max(ir.binding_info, default=-1) + 1
        self.ends = {name: (start, starts[at + 1][1] if at + 1 < len(starts) else last) for at, (name, start) in enumerate(starts)}
        # A marker impl can be visible on a later copy of a record.
        # Carry it to the first copy chosen by the join.
        self.marks = {}
        if getattr(checker, "trait_methods", {}).get(""):
            for name, mark in task_marks(checker, ir.records):
                self.marks.setdefault(name, {})[mark] = True
        # A copy of a type that is no declaration has the module of its first user, which is another one in each module.
        self.copied = {}
        for name, record in ir.records.items():
            if name.startswith("@data_"):
                self.copied[name] = record.attrs.get("module_id")
                copies.append(record.token)
        self.places = _places(copies, path, store)
        self.selection = None


class Keeping:
    """ModuleStore.keep_lowered: information needed to join a module check."""

    def __init__(self, *, include_tests=True):
        self.include_tests = include_tests
        self.provenance = None   # whether the program runs the arena pass, as last found; before the first check a guess from the texts
        self.made_at = None      # the place of what the compiler makes once for the program
        self.under = {}          # file -> the facts of the program that its module was lowered under
        self.spans = {}          # file parsed in this request -> _spans() of it, until its module is checked
        self.uncollected = 0     # requests since the last collection of collect_after_request()

    def facts(self): return self.provenance, self.made_at

    def parse(self, path, source):
        """Record declaration ends while the parser still has the token stream."""
        from crank_lang.frontend.modules import _parse_module
        ends = {}
        program = _parse_module(path, source, _declaration_ends=ends)
        self.spans[path] = _spans(program, source, ends)
        return program

    def started(self, store):
        """Before the first module of a request: the entry may have another first declaration now."""
        parsed = store.parsed.get(store.entry)
        if parsed is not None:
            place = entry_place(str(store.entry), [node for node in parsed.children if node.kind not in {"module", "import"}])
            self.made_at = place.file, place.line, place.col, place.start, place.end, place
        self._forget(store, "lowered again: first declaration of the entry")
        # Only a file that was parsed has another text: its declarations may have moved under the copies of them.
        spans = self.spans
        for file, program in store.parsed.items():
            # A parse cache may have supplied the tree without end positions.
            if file not in spans: spans[file] = _spans(program, store.sources[file])
        moved = [path for path, module in store.modules.items()
                 if _copy_moved(module.kept.places, spans)] if spans else []
        for path in moved: del store.modules[path]
        COUNTS["lowered again: a copy of a declaration that moved"] += len(moved)
        # The only guess here: check_program() corrects it, and COUNTS shows the second lowering.
        if self.provenance is None: self.provenance = any(_names_authority(source) for source in store.sources.values())

    def _forget(self, store, reason):
        facts = self.facts()
        expected = facts[0], facts[1] and facts[1][:5]
        stale = [path for path in store.modules if self.under.get(path, facts)[:2] != expected]
        for path in stale: del store.modules[path]
        if stale: COUNTS[reason] += 1
        self.under = {path: held for path, held in self.under.items() if path in store.modules}

    def taken(self, unit, program, taken):
        """The program of a unit: as the loader of a whole program writes it."""
        if unit.number and self.made_at is not None: program.attrs["made_at"] = self.made_at[5]
        for form in taken:
            if form.kind in _DECLARED: form.attrs["export"] = False

    def check(self, module, unit, permissions):
        """CheckedModule.check for a module that keeps its lowered program."""
        names, always = generic_data.CONTENT_NAMES[0], arena_provenance.ALWAYS[0]
        generic_data.CONTENT_NAMES[0], arena_provenance.ALWAYS[0] = True, self.provenance
        spans = self.spans.pop(module.path, None) or _spans(unit.program, unit.store.sources[module.path])
        try: module.check(unit, permissions)
        finally: generic_data.CONTENT_NAMES[0], arena_provenance.ALWAYS[0] = names, always
        module.kept = Kept(module.lowered, unit.number, self.provenance, module.checker, module.path, unit.store)
        module.kept.spans = spans
        # Keep the reachability result only for importers with copies.
        module.kept.selection = unit.selection if module.kept.places else None
        del module.checker
        self.under[module.path] = self.provenance, self.made_at and self.made_at[:5]
        COUNTS["lowered"] += 1
        # The answer is known as soon as one module needs the pass: nothing after it is lowered twice.
        if module.kept.needs_provenance and not self.provenance: raise _Again


_AUTHORITY_WORDS = tuple(sorted(arena_provenance.AUTHORITY_TYPES | arena_provenance.ARENA_INTRINSICS | arena_provenance.ALLOCATOR_INTRINSICS))
_AUTHORITY = re.compile(r"\b(?:%s)\b" % "|".join(_AUTHORITY_WORDS))


def _names_authority(source):
    """Whether a text has a word of the arena pass. The plain scan is far cheaper than the expression, and most texts end there."""
    return any(word in source for word in _AUTHORITY_WORDS) and _AUTHORITY.search(source) is not None


def _spans(program, source, ends=None):
    """Fingerprint each declaration at its (line, column, offset).

    For top-level functions and records, stop at the parser's closing token.
    Ignore edits after it, including comments about the next declaration.
    Hold through to the next declaration when the end is unknown.
    """
    if ends is None: ends = {}
    tokens = [part.token for node in program.children for part in (node, *(child for child in node.children if type(child) is Node and child.kind == "fn"))]
    tokens.sort(key=lambda token: token.start)
    spans = {}
    for token, after in zip(tokens, [*tokens[1:], None]):
        end = ends.get(token.start, after.start if after else len(source))
        spans[token.line, token.col, token.start] = hash(source[token.start:end])
    return spans


def _copy_moved(places, spans):
    """Look up edited files in the copied declarations, or vice versa on broad edits."""
    small, large = (spans, places) if len(spans) < len(places) else (places, spans)
    for file in small:
        if file not in large: continue
        held = places[file]
        if held is None: return True  # the copy depends on the whole file
        current = spans[file]
        for place, text in held.items():
            if current.get(place) != text: return True
    return False


def _places(copies, path, store):
    """file -> the declarations in it that a module holds copies of, as _spans() has them; None for all of its text.

    A copy of a generic function or type has the places of its declaration, which is in another file.
    The interface of that module holds no places, so this module is lowered again when that text changes."""
    places = {}
    files, own = None, (str(path), str(store.entry))
    for token in copies:
        if token.file in own: continue
        if files is None: files = {str(file): file for file in store.texts}
        if token.file not in files: continue
        file, place = files[token.file], (token.line, token.col, token.start)
        declared = store.modules[file].kept.spans if file in store.modules else {}
        # A copy that starts at no declaration: then any other text of that file moves it.
        if place not in declared:
            if places.get(file, 0) is not None: COUNTS["a copy that starts at no declaration"] += 1
            places[file] = None
        elif places.setdefault(file, {}) is not None: places[file][place] = declared[place]
    return places


_REQUESTS = [0, False]  # session_request() blocks that are open, and whether collection was on before the first
COLLECT_AFTER = 2       # requests that a session may answer without a collection (collect_after_request)


@contextmanager
def session_request():
    """Answer one request of a session that stays alive, without cyclic collection while it is answered.

    The `crank` command checks and builds with collection off, since its objects live until exit. A session
    holds kept modules instead, and every collection inside a request would walk all of them. So a request
    runs as the command does, and the session collects when the answer was given: collect_after_request().
    The answer is to be given inside the block: when collection is on again, the next allocation starts one.
    The state from before is restored on every way out, by the outermost block. Nothing else changes it:
    who does not use this keeps the collector as it is."""
    if not _REQUESTS[0]:
        _REQUESTS[1] = gc.isenabled()
        gc.disable()
    _REQUESTS[0] += 1
    try: yield
    finally:
        _REQUESTS[0] -= 1
        if not _REQUESTS[0] and _REQUESTS[1]: gc.enable()


def collect_after_request(store, idle=True):
    """Collect what the last requests left in cycles; whether it did. For the session, after the answer was given.

    With time to spare (idle) it collects each time. Without, at the latest after COLLECT_AFTER requests:
    a request on applications/kv leaves about 1.1 MB in cycles, and what a session holds has a limit of 20 MB
    (private-edit-design.md, section 8): 17.7 MB were held at most with 2, and 21.3 MB with 4."""
    keeping = store.keep_lowered
    keeping.uncollected += 1
    if not idle and keeping.uncollected < COLLECT_AFTER: return False
    keeping.uncollected = 0
    gc.collect()
    return True


def keep(store, *, include_tests=True):
    """Make store keep the lowered program of each module from its next check on."""
    store.keep_lowered = Keeping(include_tests=include_tests)
    store.modules.clear()
    store.modules_checked = False
    return store


def check_program(store):
    """store.check_modules(), with every module lowered under the program's answer about the arena pass.

    Whether the pass runs follows from the whole program (needs_arena_provenance), and it marks every function.
    The store remembers the answer. A program whose check finds that it needs the pass starts again at
    the first module that says so; one that stops needing it lowers every module again before the next join."""
    keeping = store.keep_lowered
    try: checked = store.check_modules()
    except _Again:
        keeping.provenance = True
        store.modules.clear()
        COUNTS["lowered again: arena pass needed"] += 1
        checked = store.check_modules()
    return checked


def _settle(store):
    """Before a join: a program that was lowered under the arena pass and does not need it is lowered again without.

    Only a join reads this answer, and it costs a walk of the modules that say no, so no check pays for it.
    A module keeps its answer; the walk is that of new modules, until one says yes."""
    keeping = store.keep_lowered
    if keeping.provenance and not _needed(store):
        keeping.provenance = False
        store.modules.clear()
        COUNTS["lowered again: arena pass not needed"] += 1
        store.check_modules()


def _needed(store):
    """Whether a module of a program that runs the arena pass needs it. The entry and what is near it say so first."""
    modules = _modules(store)
    if any(module.kept.needs_provenance for module in modules): return True
    # A module whose own text names an arena is the likeliest to say yes, and one that says no costs a walk.
    modules.sort(key=lambda module: not _names_authority(store.sources[module.path]))
    for held in (module.kept for module in modules):
        if held.needs_provenance is None: held.needs_provenance = arena_provenance.needs_arena_provenance(held.ir)
        if held.needs_provenance: return True
    return False


def _modules(store):
    entry = store.modules[store.entry]
    return [store.modules[path] for path in (*entry.reach, store.entry)]


def lowered_program(store, verified=False):
    """The lowered program of a checked store from its kept modules; None, with the reason in COUNTS, if they cannot be joined."""
    try: joined = join(store)
    except Unsupported: return None
    if verified: verify(store, joined)
    return joined


def _check_import_names(ir):
    # A private import in another module never reached the entry checker.
    # Preserve its global C namespace checks, including generated names
    # such as the trap hook. Leave repeated declarations (which may or
    # may not have matching ABI annotations) to the whole checker.
    from crank_lang.frontend.c_interop import validate_header_names, validate_import_records
    from crank_lang.frontend.frontend import Fault
    symbols = {fn.attrs["c_symbol"]: (None, fn) for fn in ir.foreign_functions.values()}
    if len(symbols) != len(ir.foreign_functions): raise Unsupported("C interface")
    # Each module saw its own layouts. The header has one struct of a name.
    if any(validate_import_records(ir.foreign_functions.values(), ir.records)): raise Unsupported("C interface")
    exports = ir.exports
    if symbols.keys() & exports.keys(): raise Unsupported("C interface")
    if exports:
        try:
            functions = [ir.functions[name] for name in exports.values()]
            if any(validate_header_names(functions, symbols, ir.records, ir.c_library)):
                raise Unsupported("C interface")
        except Fault as error:
            raise Unsupported("C interface") from error


def _loader_numbers(store):
    """file -> the number that ModuleLoader gives it now: depth first, implicit imports included."""
    numbers, pending = {}, [store.entry]
    while pending:
        path = pending.pop()
        if path in numbers: continue
        numbers[path] = len(numbers)
        pending.extend(reversed(store.modules[path].direct))
    return numbers


def join(store):
    """The ProgramIR of the program of store, from its kept modules."""
    if not store.modules_checked: raise Unsupported("no successful module check")
    _settle(store)
    modules = _modules(store)
    entry = modules[-1]
    kept = [module.kept for module in modules]
    functions, source = {}, {}
    with_imports, placed = [], None
    dependency_records = getattr(store, "dependency_records", False)
    for module, held in zip(modules, kept):
        number = store.numbers[module.path]
        # An importer that took in a layout of another module may also need its C interface.
        if dependency_records and any(record.attrs.get("c_layout") and record.attrs.get("module_id") != number
                                            for record in held.ir.records.values()):
            raise Unsupported("C interface")
        if getattr(held.ir, "growing", None): raise Unsupported("growing chain of copies")
        if None in getattr(held.ir, "requests", ()): raise Unsupported("copy asked outside a function")
        if held.ir.native_providers or getattr(held.ir, "c_inputs", ()): raise Unsupported("C interface")
        if held.ir.foreign_functions:
            layouts = None
            if store.record_imports and (held is entry.kept or dependency_records):
                # The discovery table used source spellings. Recheck
                # lowered signatures against this module's current layouts.
                from crank_lang.incremental.module_store import _entry_layouts
                local = [record for record in held.ir.records.values()
                         if record.attrs.get("c_layout") and record.attrs.get("module_id") == number]
                if local:
                    layouts = _entry_layouts(local, held.ir.foreign_functions.values(), exported=bool(held.ir.exports))
                    if layouts is None: raise Unsupported("C interface")
                    if held is not entry.kept:
                        # CBackend writes struct m1__Point into module.c. A store keeps
                        # its numbers when imports change, and a fresh build does not.
                        if placed is None: placed = _loader_numbers(store)
                        if placed.get(module.path) != number: raise Unsupported("C interface")
            if (not store.scalar_imports or store.permissions is not None
                    or (held is not entry.kept and not store.dependency_imports)
                    or held.ir.source_native_only_token is None
                    or not all(store.admits_import(fn, layouts) for fn in held.ir.foreign_functions.values())):
                raise Unsupported("C interface")
            with_imports.append(held.ir)
    # 1. Functions as written, module by module; then what the compiler made for them; then the tests.
    for group in ("own", "made"):
        for held in kept:
            unit = held.ir.functions
            for name in getattr(held, group):
                if name not in functions: functions[name], source[name] = unit[name], held
    for name in kept[-1].tests: functions[name], source[name] = kept[-1].ir.functions[name], kept[-1]
    # 2. Copies of generic functions go to the first function that asks, in the order of a clean lowering.
    pending = deque(functions)
    while pending:
        name = pending.popleft()
        held = source[name]
        for key in getattr(held.ir, "requests", {}).get(name, ()):
            if key not in functions:
                if key not in held.instances: raise RuntimeError(f"compiler error: {store.names()[store.numbers[_path(modules, kept, held)]] or 'the entry'} asks for {key} and does not hold it")
                functions[key], source[key] = held.instances[key], held
                pending.append(key)
    # One name is one identity: a digest that names two copies must not pass.
    made, copied = {}, {}
    for held in kept:
        for name, function in held.instances.items():
            chosen = functions.get(name)
            if chosen is not None and chosen is not function and chosen.attrs["specialization_identity"] != function.attrs["specialization_identity"]:
                raise RuntimeError(f"compiler error: two copies are named {name}")
        for name, origin in held.ir.made_names.items():
            if made.setdefault(name, origin) != origin: raise RuntimeError(f"compiler error: two things are named {name}")
        for name, owner in held.copied.items():
            if copied.setdefault(name, owner) != owner: raise Unsupported("type copy that belongs to its first user")
    # 3. Facts of the program.
    ir = ProgramIR(c_library=entry.lowered.c_library)
    # The current lock check supplies link inputs even on a complete
    # module cache hit. Do not retain a previous request's manifest.
    if getattr(store, "c_inputs", ()): ir.c_inputs = store.c_inputs
    for unit in with_imports:
        # The loader visits dependencies before their importers. Native
        # evidence searches that order backwards, so the final unit with
        # a declaration supplies the token chosen before specialization.
        if ir.foreign_functions.keys() & unit.foreign_functions.keys(): raise Unsupported("C interface")
        ir.foreign_functions.update(unit.foreign_functions)
        ir.source_native_only_token = unit.source_native_only_token
    keeping = store.keep_lowered
    facts = keeping.provenance, keeping.made_at and keeping.made_at[:5]
    if any(keeping.under[module.path] != facts for module in modules): raise RuntimeError("compiler error: kept modules were lowered under different facts of the program")
    if keeping.provenance != any(held.needs_provenance for held in kept): raise Unsupported("arena pass answer")
    ir.functions = functions
    records, contexts, environments = ir.records, ir.contexts, ir.closure_environments
    consume, close, tasks, arenas, moving = set(), set(), set(), set(), set()
    # A declared type comes from its own module, which is the first to hold it; then the copies of generic types.
    copies = {}
    for held in kept:
        for name, record in held.ir.records.items():
            target = copies if name.startswith(("@data_", "int.")) else records
            target.setdefault(name, record)
        for name, context in held.ir.contexts.items(): contexts.setdefault(name, context)
    records.update(copies)
    if with_imports and with_imports[0] is not entry.lowered: _check_import_names(ir)
    # The compiler writes IO for each program, with the streams that the program has: the fullest one is the program's.
    io = max((held.ir.contexts["IO"] for held in kept if "IO" in held.ir.contexts), key=lambda context: len(context.children), default=None)
    if io is not None: records["IO"] = contexts["IO"] = io
    # The kept type stays as it is: the program gets a copy with the mark.
    for held in kept:
        for name, marks in held.marks.items():
            record = records[name]
            if any(not record.attrs.get(mark) for mark in marks):
                marked = Node(record.kind, record.token, record.value, record.children, {**record.attrs, **marks})
                records[name] = marked
                if contexts.get(name) is record: contexts[name] = marked
    for held in kept:
        unit = held.ir
        environments.update(unit.closure_environments)
        consume |= unit.must_consume; close |= unit.must_close
        tasks |= unit.task_functions; arenas |= unit.arena_parameters; moving |= unit.moving_views
        for file, name in unit.module_files.items(): ir.module_files.setdefault(file, name)
    ir.must_consume, ir.must_close = frozenset(consume), frozenset(close)
    ir.task_functions, ir.arena_parameters, ir.moving_views = (names & functions.keys() for names in (tasks, arenas, moving))
    ir.tests = list(entry.lowered.tests)
    info = ir.binding_info
    for name, held in source.items():
        first, after = held.ends[name]
        bindings = held.ir.binding_info
        for binding in range(first, after): info[binding] = bindings[binding]
    ir.made_names, ir.module_names = made, store.names()
    # The store names every file it ever read, and a clean build those of the program: a second file of one name is ~2 in one of them only.
    if any("~" in ir.module_names[store.numbers[module.path]] for module in modules): raise Unsupported("two files under one module name")
    ir.program = Node("program", entry.lowered.program.token,
                      children=[*records.values(), *ir.foreign_functions.values(), *functions.values()],
                      attrs={"c_library": ir.c_library})
    # An unimported dependency can acquire a manifest without changing any
    # source or import target. Use this request's validated table for reports.
    ir.source_folder, ir.source_collections = entry.lowered.source_folder, store.source_collections()
    ir.permissions = store.permissions
    COUNTS["joined"] += 1
    return ir


def _path(modules, kept, held):
    return modules[kept.index(held)].path


# The comparison with a clean build. It may walk everything: it is the check, not the step.

_COPY = re.compile(r"[\w@]+?__ct_\d+_*")


class _Canonical:
    """A program's parts with every numbered name replaced by what it stands for.

    Numbered names are those of modules (m3__), of copies of generic types (@data_N) and functions
    (__ct_N), of closures, and of bindings. Nothing else is renamed, ignored or reordered."""

    def __init__(self, ir):
        self.names = StableNames(ir.module_names, ir.made_names)
        self.copies = {name: "<" + self.names.text(function.attrs["specialization_identity"]) + ">"
                       for name, function in ir.functions.items() if "specialization_identity" in function.attrs}
        self.bindings, self._texts = ir.binding_info, {}

    def text(self, text):
        known = self._texts.get(text)
        if known is None:
            renamed = text
            if "__ct_" in renamed: renamed = _COPY.sub(lambda match: self.copies.get(match[0], match[0]), renamed)
            known = self._texts[text] = self.names.text(renamed)
        return known

    def of(self, value):
        """value as plain data. Its bindings are numbered from 0 within it."""
        found = set()
        raw = self._raw(value, found)
        return _ranked(raw, {number: at for at, number in enumerate(sorted(found))})

    def _raw(self, value, found):
        kind = type(value)
        if kind is str: return self.text(value)
        if kind is bool or value is None or kind is float: return value
        if kind is int:
            if value >= 1 << 32 and value in self.bindings:
                found.add(value)
                return ("B", value)
            return value
        if kind is Node:
            token = value.token
            held = {"kind": value.kind, "value": value.value if value.kind == "literal" and type(value.value) is int else self._raw(value.value, found),
                    "token": (token.file, token.line, token.col, token.start, token.end),
                    "children": [self._raw(child, found) for child in value.children]}
            for key, part in value.attrs.items():
                if key == "module_id": held["@module_id"] = self.names.modules[part] if part >= 0 else part  # -1: of no module
                # C symbols are literal linker names, even when they start
                # with a Crank module prefix such as m0__.
                elif key == "c_symbol": held["@c_symbol"] = part
                elif key == "binding" and type(part) is int:
                    found.add(part)
                    held["@binding"] = ("B", part)
                else: held["@" + str(key)] = self._raw(part, found)
            return held
        if kind is Ty or kind is Affine: return self.text(str(value))
        if kind is Token: return ("token", value.file, value.line, value.col)
        if kind is list or kind is tuple: return [self._raw(item, found) for item in value]
        if kind is dict: return {"dict": [(self._raw(key, found), self._raw(item, found)) for key, item in value.items()]}
        if kind is set or kind is frozenset: return {"set": [self._raw(item, found) for item in value]}
        if kind is StaticTable: return ("table", self.text(str(value.symbol)))
        return ("object", kind.__name__, self.text(repr(value)))


def _ranked(raw, ranks):
    kind = type(raw)
    if kind is tuple:
        if len(raw) == 2 and raw[0] == "B": return f"binding {ranks[raw[1]]}"
        return tuple(_ranked(item, ranks) for item in raw)
    if kind is list: return [_ranked(item, ranks) for item in raw]
    if kind is dict:
        if len(raw) == 1 and "set" in raw: return {"set": sorted((_ranked(item, ranks) for item in raw["set"]), key=repr)}
        if len(raw) == 1 and "dict" in raw: return {"dict": [(_ranked(key, ranks), _ranked(item, ranks)) for key, item in raw["dict"]]}
        return {key: _ranked(item, ranks) for key, item in raw.items()}
    return raw


def _first(left, right, path=()):
    """Where two canonical values first differ, as text; None if they are equal."""
    if type(left) is not type(right): return f"{'.'.join(path)}: {str(left)[:60]} / {str(right)[:60]}"
    if type(left) is dict:
        if left.get("kind") == right.get("kind") and "kind" in left: path = (*path, left["kind"])
        for key in sorted(left.keys() | right.keys()):
            if key not in left or key not in right: return f"{'.'.join((*path, key))}: only in the {'clean' if key in right else 'joined'} program"
            found = _first(left[key], right[key], (*path, key))
            if found: return found
        return None
    if type(left) in (list, tuple):
        if len(left) != len(right): return f"{'.'.join(path)}: {len(left)} / {len(right)} items"
        for one, other in zip(left, right):
            found = _first(one, other, path)
            if found: return found
        return None
    return None if left == right else f"{'.'.join(path)}: {str(left)[:60]} / {str(right)[:60]}"


def difference(joined, clean, limit=20):
    """Each part in which the joined program is not the clean one after renaming, as (part, detail). Empty when they are equal."""
    ours, theirs = _Canonical(joined), _Canonical(clean)
    found = []
    def note(part, detail):
        if len(found) < limit: found.append((part, detail))
    def named(canonical, table):
        result = {}
        for name, value in table.items():
            if result.setdefault(canonical.text(name), value) is not value: note("names", f"two parts are named {canonical.text(name)}")
        return result
    for part in ("functions", "records", "contexts"):
        left, right = named(ours, getattr(joined, part)), named(theirs, getattr(clean, part))
        for name in left.keys() - right.keys(): note(part, f"{_module(ours, left[name])}: {name} is only in the joined program")
        for name in right.keys() - left.keys(): note(part, f"{_module(theirs, right[name])}: {name} is only in the clean program")
        for name in left.keys() & right.keys():
            where = _first(ours.of(left[name]), theirs.of(right[name]))
            if where: note(part, f"{_module(ours, left[name])}: {name}: {where}")
        if list(left) != list(right):
            # What the compiler makes while it checks stands in the order of that check, which no module has.
            # No output depends on it (stable_names.function_order, CBackend.ordered_types); ORDER counts these.
            def made(table, name):
                attrs = table[name].attrs
                return part == "functions" and "module_id" not in attrs or "compiler_helper" in attrs or name.startswith(("Ty(", "int.")) or "closure" in name
            strict = [[name for name in table if not made(table, name)] for table in (left, right)]
            if strict[0] != strict[1]:
                at = next((at for at, (one, other) in enumerate(zip(*strict)) if one != other), 0)
                note(part + " order", f"at {at}: {strict[0][at:at + 1]} / {strict[1][at:at + 1]}")
            else: ORDER[part] += 1
    def same(part, left, right):
        if left != right: note(part, f"{str(left)[:150]} / {str(right)[:150]}")
    same("tests", [ours.text(test.value) for test in joined.tests], [theirs.text(test.value) for test in clean.tests])
    for part in ("task_functions", "arena_parameters", "moving_views", "must_consume", "must_close"):
        same(part, sorted(map(ours.text, getattr(joined, part))), sorted(map(theirs.text, getattr(clean, part))))
    same("closure_environments", ours.of(joined.closure_environments), theirs.of(clean.closure_environments))
    same("made_names", sorted({ours.text(name) for name in joined.made_names} ^ {theirs.text(name) for name in clean.made_names}), [])
    # By file: the numbers of modules are those of each compiler, and a store keeps the number of a file that left the program.
    same("module_files", sorted(joined.module_files.items()), sorted(clean.module_files.items()))
    same("c_library", joined.c_library, clean.c_library)
    same("exports", ours.of(joined.exports), theirs.of(clean.exports))
    if joined.foreign_functions or clean.foreign_functions:
        # Backends can read either the ordered symbol table or the program
        # declarations. Check both, including the placement before guest code.
        def foreign_nodes(ir):
            return [(at, form) for at, form in enumerate(ir.program.children) if form.attrs.get("foreign")]
        same("foreign_functions", ours.of(joined.foreign_functions), theirs.of(clean.foreign_functions))
        same("foreign declarations", ours.of(foreign_nodes(joined)), theirs.of(foreign_nodes(clean)))
    same("source_native_only_token", joined.source_native_only_token, clean.source_native_only_token)
    same("c_inputs", getattr(joined, "c_inputs", ()), getattr(clean, "c_inputs", ()))
    # Bindings: those of each function, in its order.
    def bindings(canonical, ir):
        result = {}
        for name, function in ir.functions.items():
            numbers = sorted({node.attrs["binding"] for node in _nodes(function) if type(node.attrs.get("binding")) is int})
            result[canonical.text(name)] = canonical.of([ir.binding_info.get(number) for number in numbers])
        return result
    left, right = bindings(ours, joined), bindings(theirs, clean)
    for name in left.keys() & right.keys():
        where = _first(left[name], right[name])
        if where: note("binding_info", f"{name}: {where}")
    same("binding_info size", len(joined.binding_info), len(clean.binding_info))
    return found


def _module(canonical, part):
    """Where a function or a type is from, for the message."""
    number = part.attrs.get("module_id", -1)
    return "made by the compiler" if number < 0 else "module " + (canonical.names.modules[number] or "of the entry")


def verify(store, joined=None):
    """The joined program, after a clean build of the same files agreed with it.

    A difference is a compiler error that names the module and the part. For tests and for a mode that
    checks every answer: it costs a clean build."""
    from crank_lang.frontend.modules import ModuleLoader
    from crank_lang.ir.ir import lower
    if joined is None: joined = join(store)
    loader = ModuleLoader()
    loader.library_name = store.library_name
    checker, diagnostics = loader.check(loader.discover(store.entry))
    if diagnostics: raise RuntimeError(f"compiler error: the modules were joined, and the whole check finds {diagnostics[0].code}")
    checker.first_binding = 1 << 40  # as in a kept module: far from every other integer of the program
    checker.include_tests = store.keep_lowered.include_tests
    found = difference(joined, lower(checker), 1)
    if found: raise RuntimeError(f"compiler error: the joined program is not that of a clean build: {found[0][0]}: {found[0][1]}")
    return joined


def _nodes(value):
    pending = [value]
    while pending:
        part = pending.pop()
        kind = type(part)
        if kind is Node:
            yield part
            pending.extend(part.children); pending.extend(part.attrs.values())
        elif kind is list or kind is tuple: pending.extend(part)
        elif kind is dict: pending.extend(part.values())
