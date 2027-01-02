"""The symbol index of a program, put together from one part for each module.

A ModuleStore checks one module at a time (incremental/module_store.py). An IndexStore keeps what such a check of a module
resolves: its part. After an edit it makes the part of the edited module again. Of every other module that is still the
one that was checked, it keeps the part and moves the places in it that lie in an edited file.

The answers are those of the ordinary index. Where that does not follow from the parts, NeedsWhole asks for the ordinary
analysis:
- A place moves only with the declaration around it, and only if the text of that declaration is the same up to the place
  and the declaration shows the same to a hover.
- A function that is checked once per copy, or a generic type, gets names from each module that makes a copy. The order of
  the copies follows from the whole program. So the parts must agree on a declaration, or the question must not depend on it.
- Bodies are needed by refactorings, and the whole index by a rename: they never ask here.
"""
from bisect import bisect_right
from contextlib import contextmanager
from copy import copy
import os
from types import SimpleNamespace

from crank_lang.frontend.error_handlers import TEXT_INTRINSICS, text_declaration, text_function
from crank_lang.frontend.frontend import Fault, Node, Ty, clone_ast
from crank_lang.incremental.module_store import ModuleStore
from crank_lang.incremental.module_unit import ModuleUnit, WholeProgram
from crank_lang.tooling.lsp_server import Analysis, Server, SymbolIndex, _IMPORT_LIST, short_name, spell
from crank_lang.tooling.lsp_store import BufferStore, Later, NeedsWhole, Superseded, error_text_uses


# Captures are cloned before lowering. Keep the fields read by signatures,
# outlines, completion, error helpers and the comptime action. In particular
# compiler metadata can point back into whole bodies and other declarations.
_HEADER = frozenset(("display_name", "return", "mut_result", "mut_return", "foreign",
                     "using", "constraints", "variant_record", "type_params", "error_enum", "error_text"))
_PARAMETER = frozenset(("type", "mutable", "readonly", "comptime", "dyn_trait", "dyn_mut"))
_MEMBER = frozenset(("type", "named_fields", "private", "message"))


def _member(node, keys):
    return Node(node.kind, node.token, node.value, [], {k: v for k, v in node.attrs.items() if k in keys})


def _outside(node):
    """The declaration information visible to an editor at this stage."""
    header = _member(node, _HEADER)
    if "params" in node.attrs:
        header.attrs["params"] = [_member(param, _PARAMETER) for param in node.attrs["params"]]
    if node.kind in {"type", "enum"}:
        header.children = [_member(member, _MEMBER) for member in node.children]
    return header


_IMMUTABLE = frozenset((str, int, bool, type(None), Ty))


def _detach_headers(forms):
    """Keep the editor's projections, detaching only borrowed compiler data.

    _outside constructs private nodes, child and parameter lists, and attribute
    dictionaries. The same projection can appear in several forms. Copy its
    tokens and mutable payloads once in a single graph so a shared token or a
    link into a constraint stays shared inside the capture.
    """
    nodes, seen = [], set()
    for form in forms:
        for header in form:
            if id(header) in seen: continue
            seen.add(id(header))
            nodes.append(header)
            nodes.extend(header.children)
            nodes.extend(header.attrs.get("params", ()))
    borrowed = [(node.attrs, key) for node in nodes for key, value in node.attrs.items()
                if key != "params" and type(value) not in _IMMUTABLE]
    tokens, values, metadata = clone_ast([[node.token for node in nodes],
                                          [node.value for node in nodes],
                                          [attrs[key] for attrs, key in borrowed]])
    for node, token, value in zip(nodes, tokens, values):
        node.token, node.value = token, value
    for (attrs, key), value in zip(borrowed, metadata):
        attrs[key] = value
    return forms


def _unchanged_member(node, early, keys):
    """Compare the projected attributes without allocating another node."""
    if node.token is not early.token or node.kind != early.kind or node.value is not early.value:
        return False
    remaining = len(early.attrs)
    if keys is _HEADER:
        if ("params" in node.attrs) != ("params" in early.attrs): return False
        if "params" in early.attrs: remaining -= 1
    for key, value in node.attrs.items():
        if key in keys:
            # Identity also handles links to cyclic compiler metadata.
            if key not in early.attrs or value is not early.attrs[key]: return False
            remaining -= 1
    return remaining == 0


def _unchanged_header(node, early):
    if not _unchanged_member(node, early, _HEADER): return False
    if "params" in node.attrs:
        params, old = node.attrs["params"], early.attrs["params"]
        if len(params) != len(old): return False
        for param, prior in zip(params, old):
            if not _unchanged_member(param, prior, _PARAMETER): return False
    if node.kind in {"type", "enum"}:
        if len(node.children) != len(early.children): return False
        for member, prior in zip(node.children, early.children):
            if not _unchanged_member(member, prior, _MEMBER): return False
    return True


def _checked_header(node, early):
    """Reuse a projection only within the same check of the same declaration."""
    if _unchanged_header(node, early): return early
    current = _outside(node)
    # A constraint or type parameter can refer to an arbitrary compiler
    # graph. Compare the projected headers only when those lists are the
    # same objects, so equality never walks their contents.
    if (early.attrs.get("constraints") is current.attrs.get("constraints")
            and early.attrs.get("type_params") is current.attrs.get("type_params")
            and current == early):
        return early
    return current


def _same_headers(left, right):
    return len(left) == len(right) and all(a is b for a, b in zip(left, right))


# In which form the ordinary index finds the declarations: of a program with a fault, of a sound one with generic types, and of
# one without. The check ends with a pass over declarations (distinct_types.erase), but not over the functions that generic data copied.
FAULTY, GENERIC, PLAIN = range(3)


class Declarations:
    """The top-level declarations of one file in one text."""

    def __init__(self, file, text, nodes):
        self.file, self.text, self.nodes = file, text, nodes  # nodes: a list for each form
        places = {}
        for node in nodes[FAULTY]:
            if node.token.file: places.setdefault(node.token.start, (node.kind, node.value))
        self.starts = sorted(places)
        self.keys = [places[start] for start in self.starts]
        self.where = {}
        for number, key in enumerate(self.keys):
            self.where[key] = None if key in self.where else number
        self.indexed, self.shown = {}, {}
        self.has_import_list = _IMPORT_LIST.search(text) is not None

    def index(self, form):
        """A SymbolIndex with the declarations alone."""
        nodes = self.nodes[form]
        key = id(nodes)
        if key not in self.indexed:
            made = SymbolIndex({self.file: self.text})
            Server._index_declarations(SimpleNamespace(children=nodes), made)
            self.indexed[key] = made
        return self.indexed[key]

    def show(self, number, form):
        """All that a hover over a declaration or a member of it shows."""
        key = id(self.nodes[form])
        if key not in self.shown:
            shown = [[] for _ in range(len(self.starts) + 1)]
            for start, _, hover, _ in self.index(form).occurrences.get(self.file, ()): shown[bisect_right(self.starts, start)].append(hover)
            self.shown[key] = shown
        return self.shown[key][number + 1]


class Moves:
    """Places of one text of a file in another one."""

    def __init__(self, old, new, forms):
        self.old, self.new, self.forms, self.known = old, new, forms, {}

    def _declaration(self, number):
        """(where it began, the new place of that, how much of its text is the same, whether a hover shows the same)."""
        old, new = self.old, self.new
        if number < 0:
            begin = at = 0
            same = min(old.starts[0] if old.starts else len(old.text), new.starts[0] if new.starts else len(new.text))
            end, stop, shows = same, same, True
        else:
            to = new.where.get(old.keys[number])
            if to is None or old.where[old.keys[number]] is None: raise NeedsWhole
            begin, at = old.starts[number], new.starts[to]
            end, stop = (rows.starts[n + 1] if n + 1 < len(rows.starts) else len(rows.text) for rows, n in ((old, number), (new, to)))
            # A module checked with generic data rules out PLAIN for the
            # entire graph. If an edit made that form possible again, the
            # previous capture cannot vouch for a hover in that form.
            shows = len(old.nodes) >= len(new.nodes) and all(
                old.show(number, form) == new.show(to, form) for form in self.forms if form < len(new.nodes))
        same = len(os.path.commonprefix((old.text[begin:end], new.text[at:stop])))
        return begin, at, same, shows

    def __call__(self, start, end, shown=False):
        number = bisect_right(self.old.starts, start) - 1
        if number not in self.known: self.known[number] = self._declaration(number)
        begin, at, same, shows = self.known[number]
        # The text goes on in the same way after the name, or the next letter could belong to it.
        if end - begin >= same or shown and not shows: raise NeedsWhole
        return start - begin + at, end - begin + at


class Part:
    """What the check of one module resolved: file -> the occurrences there, in the order of the check."""

    def __init__(self, files, closures, declarations, included, reads):
        self.files, self.closures = files, closures
        self.included = included          # the same for the variants that its enums include, for each form of the declarations
        self.declarations = declarations  # file -> the Declarations that the places in it are from
        self.reads = reads                # file -> the files with an occurrence that points there

    def moved(self, now, forms):
        """This part with the places in the files as they are now. forms: those that the declarations may have in this state."""
        moves = {file: Moves(old, now[file], forms) for file, old in self.declarations.items() if now[file] is not old}
        touched = {file for file in moves if file in self.files}.union(*(self.reads.get(file, ()) for file in moves))
        closures = self.closures
        if any(where[0] in moves for where in closures):
            closures = {(where[0], *moves[where[0]](*where[1:])) if where[0] in moves else where: text for where, text in closures.items()}
        if not touched and closures is self.closures and not any(file in moves for held in self.included for file in held): return self
        targets, files = {None: None}, dict(self.files)

        def target_now(target):
            if target not in targets:
                move = moves.get(target[0])
                targets[target] = target if move is None else (target[0], *move(target[1], target[2], True))
            return targets[target]

        def items_now(file, items):
            move = moves.get(file) or (lambda start, end: (start, end))
            return [(*move(start, end), hover, target_now(target)) for start, end, hover, target in items]
        for file in touched: files[file] = items_now(file, self.files[file])
        included = [{file: items_now(file, items) if file in moves else items for file, items in held.items()} for held in self.included]
        # Relocation changes offsets but never the files at either end.
        return Part(files, closures, {file: now[file] for file in self.declarations}, included, self.reads)


# Only unambiguous ASCII word boundaries take the direct path. Let
# name_span handle any other character, including Unicode neighbors.
_DELIMITERS = frozenset(" \t\n\r.,:;()[]{}+-*/%=<>!?&|^~")


class _Sink(SymbolIndex):
    """The index sink of the check of one module."""

    _bindings = None
    _local_source = None

    def __init__(self, sources, file, texts):
        super().__init__(sources)
        self.file, self.texts, self.early, self.reached_bodies = file, texts, None, False

    @contextmanager
    def checking(self, stop):
        """A captured sink can outlive the request that collected its spans."""
        self.stop, self._bindings, self._targets = stop, {}, {}
        self._local_source = self.sources.get(self.file) if self.sources and self.file else None
        try: yield
        finally: self.stop = self._bindings = self._body_hovers = self._targets = self._local_source = None

    def site(self, token, name):
        # Most resolved uses in a module point directly at an identifier
        # in its own text. Check that text even for an exact token: generic
        # and synthesized nodes can carry offsets from other declarations.
        source = self._local_source
        if (source is not None and token is not None and token.file == self.file
                and name.isidentifier() and "__" not in name):
            start = token.start
            end = start + len(name)
            if (start >= 0 and source.startswith(name, start)
                    and (not start or source[start - 1] in _DELIMITERS)
                    and (end == len(source) or source[end] in _DELIMITERS)):
                if self.stop is not None and self.stop(): raise Superseded
                return self.file, start, end
        return super().site(token, name)

    def definition(self, token, name, ty):
        # The checker reports local definitions before their reads. A ref's
        # definition may display "mut" based on the source at the binding,
        # whereas its reads depend on writable_result. Keep those separate.
        if self._bindings is None or type(ty) is not Ty or ty.name == "ref":
            return super().definition(token, name, ty)
        where = self.site(token, name)
        if where is not None:
            hover = f"{short_name(name)}: {spell(ty)}"
            self._bindings[token.file, token.start, name] = ty, where, hover
            self.add(where, hover, where)

    def reference(self, token, name, declaration, ty):
        # Cache only the target and display. Every read still resolves its
        # own location, polls cancellation and records its own occurrence.
        if (self._bindings is None or type(ty) is not Ty or ty.name == "ref" or declaration is None
                or declaration.kind in {"type", "enum"} or declaration.token is None):
            return super().reference(token, name, declaration, ty)
        where = self.site(token, name)
        if where is None: return
        origin = declaration.token
        key = origin.file, origin.start, name
        binding = self._bindings.get(key)
        # Enum constructors can create a fresh Ty for each use of the
        # same variant. Compare bare types by value, including any runtime
        # tag on the cached type. Never walk a nested specialization here.
        if binding is None or (binding[0] is not ty and (
                ty.elem is not None or ty.size is not None or ty.args or binding[0] != ty)):
            target = self.site(origin, name)
            hover = f"{short_name(name)}: {spell(ty)}"
            if target is not None: self._bindings[key] = ty, target, hover
        else:
            _, target, hover = binding
        self.add(where, hover, target)

    def own(self, program): return [node for node in program.children if not node.token.file or self._file(node.token) == self.file]

    def declared(self, program):
        # One use of error_message or error_name anywhere gives every error enum such a function.
        self.nodes = self.own(program)
        enums = [node for node in self.nodes if node.attrs.get("error_enum") and node.token.file]
        if enums: declared = {node.value for node in program.children}
        self.missing_texts = set()
        for enum in enums:
            for text in TEXT_INTRINSICS:
                if text_function(text, enum.value) in declared:
                    continue
                if text in self.texts:
                    helper = text_declaration(text, enum)
                    program.children.append(helper)
                    self.nodes.append(helper)
                else:
                    # An ordinary check has already synthesized the helpers
                    # used locally. A later importer may need another one.
                    self.missing_texts.add(text)
        self.early = [*map(_outside, self.nodes)]

    def forms(self, program, generic):
        """Only keep the declaration forms the joined index can select."""
        checked = [early if node.kind == "fn" else _checked_header(node, early)
                   for node, early in zip(self.nodes, self.early)]
        if _same_headers(checked, self.early): checked = self.early
        # A plain module may still have a generic importer, so keep both.
        if generic: return self.early, checked
        # A plain check may rewrite functions or generate new declarations
        # in a different order. Only match the original nodes by identity.
        headers = {id(node): header for node, header in zip(self.nodes, checked)}
        plain = []
        for node in self.own(program):
            header = headers.get(id(node))
            if header is None: header = _outside(node)
            elif node.kind == "fn": header = _checked_header(node, header)
            plain.append(header)
        if _same_headers(plain, checked): plain = checked
        return self.early, checked, plain

    # Code actions require whole analysis. These callbacks contribute
    # neither spans nor declarations to a module index.
    def excess_mut(self, token, function, param): pass
    def missing_arms(self, node, declaration, missing): pass
    def missing_rest(self, node, first): pass

    def bodies(self):
        self.reached_bodies = True
        # Headers may still change while declarations are checked, for
        # example when an enum includes variants from another module.
        if self._bindings is not None: self._body_hovers = {}


class _ReferenceUnit(ModuleUnit):
    """Observe the module check before lowering consumes declaration bodies."""

    def check(self, program, **options):
        if self.store.capture_only is not None and self.path != self.store.capture_only:
            return super().check(program, **options)
        sink = _Sink(self.store.capture_sources, str(self.path), frozenset())
        with sink.checking(self.store.stop):
            checker, found = super().check(program, index_sink=sink, **options)
        if not found and sink.reached_bodies:
            # Lowering can consume the AST. Keep only independent declaration
            # forms and resolved spans, never the checker or its function bodies.
            generic = checker.program is not program
            forms = _detach_headers(sink.forms(program, generic))
            del sink.nodes, sink.early
            self.store.captured[self.path] = sink, forms, generic, tuple(self.adopted)
        return checker, found


class _CaptureStore(BufferStore):
    """Temporary index parts belong to one importer check, even across interrupted requests."""

    unit_type = _ReferenceUnit
    capture_only = None
    stop = None

    def __init__(self, entry, buffers):
        super().__init__(entry, buffers)
        self.parsed_helpers = {}  # path -> decoded text digest and helper names

    def _parse(self, path):
        program = super()._parse(path)
        # Capture the result before the checker rewrites the only tree.
        # The index may join a different set of files, so retain names
        # per source rather than a program-wide answer.
        if self.capture_sources is not None and not self.held[path][3].isdisjoint(TEXT_INTRINSICS):
            try: names = error_text_uses(program, words=self.held[path][3])
            except NeedsWhole: pass  # Leave a shadowed name to ordinary analysis.
            else: self.parsed_helpers[path] = self.texts[path], frozenset(names)
        return program

    def clear_capture(self):
        super().clear_capture()
        self.capture_only = None

    def _text(self, path):
        # Record each read once, including implicit modules discovered
        # during checking after the initial import traversal.
        result = super()._text(path)
        if self.capture_sources is not None:
            self.capture_sources[str(path)] = result[0]
        return result

    def check_resident(self):
        self.captured = {}
        self.capture_sources = {} if self.unit_type is not ModuleUnit else None
        answer = None
        try:
            answer = super().check_resident()
            return answer
        finally:
            self.capture_sources = self.capture_only = None
            if self.parsed_helpers:
                self.parsed_helpers = {path: pair for path, pair in self.parsed_helpers.items()
                                       if self.texts.get(path) == pair[0]}
            if answer is None or self.found is not None:
                self.captured.clear()


class _OpeningUnit(_ReferenceUnit):
    def check(self, program, **options):
        answer = super().check(program, **options)
        # Importers consume the analysis summaries. No program is joined
        # or exported from these temporary module IRs.
        if not self.store.keep_lowered:
            answer[0]._discard_editor_ir = True
        if self.path in self.store.captured:
            # Keep resolved occurrences and closures. Release the old overlay
            # and lookup tables used only while recording or by whole analyses.
            sink = self.store.captured[self.path][0]
            sink.sources = None
            sink._after_colon.clear()
            sink._resolved.clear()
            sink.shorthand.clear()
        return answer


class OpeningStore(_CaptureStore):
    """Reuse the first project's checked spans until navigation needs them."""

    unit_type = _OpeningUnit
    opening_parts = None
    prior_entry = None

    def __init__(self, entry, buffers, *, bundled_donor=None):
        super().__init__(entry, buffers)
        self.bundled_donor = bundled_donor

    def _known_imports(self, path):
        project = self.bundled_donor
        if project is None or not project.modules_checked or self.keeps_calls != project.keeps_calls:
            return super()._known_imports(path)
        # Reuse syntax only. _follow still resolves all spellings under the
        # new project, and _check parses on demand for any semantic miss.
        from crank_lang.frontend.modules import in_bundled_folder
        original = project.modules.get(path)
        if (original is None or path == self.entry or path == project.entry or not in_bundled_folder(path)
                or original.source != self.texts[path] or project.sources[path] != self.sources[path]):
            return None
        if original.tasks: self.tasks.add(path)
        helpers = project.parsed_helpers.get(path)
        if helpers and helpers[0] == original.source: self.parsed_helpers[path] = helpers
        return original

    def _start(self):
        project = self.bundled_donor
        try: super()._start()
        finally: self.bundled_donor = None
        if (project is None or not project.modules_checked or self.found is not None
                or self.pins_differ or self.keeps_calls != project.keeps_calls):
            return
        self._borrow_bundled(project)

    def _borrow_bundled(self, project):
        """Reuse only a closed set of bundled modules after fresh discovery.

        This project's own permissions, lockfile, overlays and import
        resolutions have already run. Keep its file numbers unchanged. A
        changed or implicitly discovered dependency makes its users miss too.
        """
        from crank_lang.frontend.modules import in_bundled_folder
        from crank_lang.ir.stable_names import StableNames
        names = self.checked_names
        for path in project.modules[project.entry].reach:
            slot = self.numbers.get(path)
            if (not slot or project.numbers[path] != slot or not in_bundled_folder(path)
                    or project.names()[slot] != names[slot]):
                continue
            original = project.modules[path]
            if (original.source != self.texts[path] or project.sources[path] != self.sources[path]
                    or original.targets != self.targets[path][1]
                    or any(dep not in self.modules or project.modules[dep] is not used
                           for dep, used in original.used.items())):
                continue
            # A matching capture or finished part avoids shifting the body
            # check to first navigation. Keep overlay references and mutable
            # relocation cursors private, as for a sibling entry.
            opening = project.opening_parts.get(path) if project.opening_parts else None
            part = project.index.sound.get(str(path)) if project.index is not None else None
            if opening and opening[0] is original.graph_version:
                sink, forms, generic, reach = opening[1]
                sink = copy(sink)
                sink._resolved = {}
                self.captured[path] = sink, forms, generic, reach
            elif part is None or part.module is not original:
                continue
            module = self.modules[path] = copy(original)
            module.used = {dep: self.modules[dep] for dep in original.used}
            module.placed, module._digests, module._declarations = {}, {}, {}
            module.files = [str(file) for file in self.files]
            module.names = StableNames((*names[:slot], "", *names[slot + 1:]))
            self.parsed.pop(path, None)
        if self.modules and project.index is not None:
            self.index = IndexStore()
            self.index.borrow_opening(self, project.index, self.stop)

    def clear_capture(self):
        super().clear_capture()
        self.prior_entry = None

    @property
    def opening(self):
        return self.opening_parts.get(self.entry) if self.opening_parts else None

    def check_resident(self):
        previous, self.opening_parts = self.opening_parts, {}
        edited, self.prior_entry = self.capture_only, None
        if self.turn: self.unit_type = _OpeningUnit if edited is not None else ModuleUnit
        if edited is not None and previous and self.entry in previous and edited in previous:
            entry, old_text = self.modules[self.entry], self.sources[edited]
        else:
            entry = None
        answer = super().check_resident()
        if self.modules_checked and not self.ownership and self.found is None:
            # graph_version changes even for a private edit anywhere below
            # the module. Pin failures, saves and faults drop all captures.
            if previous:
                self.opening_parts = {path: held for path, held in previous.items()
                                      if path in self.modules and self.modules[path].graph_version is held[0]}
            # The compiler can keep the entry across a private dependency
            # edit. Its spans still need the old declarations for relocation.
            # Only one source can have changed, and only until navigation.
            if (entry is not None and self.modules[self.entry] is entry and edited in self.captured
                    and all(path == edited or path in self.opening_parts for path in entry.reach)):
                _, prior = previous[self.entry]
                _, dependency = previous[edited]
                self.prior_entry = prior, str(edited), old_text, dependency[1]
            for path, capture in self.captured.items():
                self.opening_parts[path] = self.modules[path].graph_version, capture
        self.captured.clear()
        return answer

    def take_opening(self, sources, *, entry_only=False):
        if not self.opening_parts: return
        for path in (self.entry,) if entry_only else tuple(self.opening_parts):
            _, capture = self.opening_parts.pop(path)
            capture[0].sources = sources
            self.captured[path] = capture


class ReferenceStore(_CaptureStore):
    """Unopened importers need an index on every references request."""


class SiblingStore(BufferStore):
    """Start an entry with dependencies already checked in the navigated graph."""

    def __init__(self, entry, buffers, *, sibling=None):
        super().__init__(entry, buffers)
        self.sibling = sibling

    def _start(self):
        sibling, self.sibling = self.sibling, None
        if (sibling is None or not sibling.modules_checked or len(sibling.modules) < 2
                or self.entry.parent != sibling.entry.parent or self.entry == sibling.entry
                or len(sibling.files) != len(sibling.modules)):
            return super()._start()

        # Slot zero is the sibling's entry. Keep the other slot numbers
        # and share the read-only interface trees, never the entry result.
        # Each store advances its own dependency and index cursors.
        paths = sibling.files[1:]
        shared = paths
        promoted = sibling.numbers.get(self.entry)
        if promoted is not None:
            # The edited file was an import in the other graph. Check it
            # anew as entry zero (including tests). Reserve its old number
            # for the former entry. Only modules strictly below it keep
            # their identity, so none can refer to either exchanged slot.
            shared = sibling.modules[self.entry].reach
            if not shared:
                return super()._start()
            paths[promoted - 1] = sibling.entry
        modules = {path: copy(sibling.modules[path]) for path in shared}
        sound = {}
        for path, module in modules.items():
            if any(sibling.modules.get(dep) is not used or dep not in modules
                   for dep, used in module.used.items()):
                return super()._start()
            module.used = {dep: modules[dep] for dep in module.used}
            module.placed, module._digests, module._declarations = {}, {}, {}
            module.files = [str(self.entry), *module.files[1:]]
            if promoted is not None and promoted < len(module.files):
                module.files[promoted] = str(sibling.entry)
            if sibling.index is not None:
                part = sibling.index.sound.get(str(path))
                if part is not None and part.module is sibling.modules[path]:
                    held = sound[str(path)] = copy(part)
                    held.module = module
        self.files.extend(paths)
        self.numbers.update({path: number for number, path in enumerate(paths, 1)})
        self.modules = modules
        # Borrow immutable source records alongside the modules. read_file
        # still hashes current bytes, but unchanged files need no decoding
        # or word scan. Buffer and disk newline handling must stay distinct.
        self.held = {path: sibling.held[path] for path in shared}
        self.from_buffers = sibling.from_buffers.intersection(shared)
        self.tasks = sibling.tasks.intersection(shared)
        self.keeps_calls = sibling.keeps_calls
        # Resolve all current imports and pins first. This store has no
        # checked names yet. Validate the borrowed slots below before any
        # check can use their interfaces.
        try:
            super()._start()
        finally:
            # A parse fault in the new entry can interrupt discovery and
            # leave this store resident for the next edit.
            if not self.checked_names: self.modules.clear()
        if self.permissions != sibling.permissions or self.named != sibling.named:
            self.modules.clear()
        elif promoted is not None:
            previous = sibling.names()
            if any(self.checked_names[self.numbers[path]] != previous[self.numbers[path]] for path in shared):
                self.modules.clear()
        elif self.modules:
            previous = sibling.checked_names
            if self.checked_names[:len(previous)] != previous:
                changed = {self.files[i] for i, name in enumerate(previous) if self.checked_names[i] != name}
                if not changed.isdisjoint(self.sources):
                    self.modules.clear()
                else:
                    # An importer that omits project:extra leaves its old
                    # slot named "extra". Discard that interface and every
                    # transitive user. Other slots retain their identities.
                    for path in shared:
                        if path in changed or not changed.isdisjoint(modules[path].reach):
                            del modules[path]
                            sound.pop(str(path), None)
        if self.modules and sound:
            self.index = IndexStore()
            self.index.sound = sound
            self.index.texts = sibling.index.texts
            self.index.naming = sibling.index.naming.copy()


class SiblingReferenceStore(SiblingStore, ReferenceStore):
    """Reuse an open entry's dependencies for a closed importer's first index."""

    def _start(self):
        sibling = self.sibling
        super()._start()
        if sibling is None: return
        # The donor just refreshed these disk inputs for its own entry.
        # Check them under this importer's graph too. Unchanged dependencies
        # retain their checked modules and private index cursors.
        for path in sibling.refreshed_inputs:
            self.modules.pop(path, None)
            if self.index is not None: self.index.sound.pop(str(path), None)


class FirstEditStore(SiblingStore, _CaptureStore):
    """Observe a navigated importer's first check or an opened dependency."""

    def capture_first_edit(self):
        # The same source has different names as entry zero and as an
        # import. Keep each check's own spans for the first navigation.
        if self.turn != 1 or self.index is not None or self.opening_importer is None: return
        importer = self.opening_importer()
        if importer is not None and importer.index is None:
            importer.capture_only = self.capture_only = self.entry

    def check_resident(self):
        if self.turn: self.unit_type = _ReferenceUnit if self.capture_only is not None else ModuleUnit
        return super().check_resident()


class _Checked:
    """The part of one check of a module, which stays as it is, and that part with the places of now."""

    def __init__(self, module, part, own, generic, reach):
        self.module, self.part, self.own, self.generic, self.reach = module, part, own, generic, reach
        self.now = part


class IndexStore:
    """The parts of the modules of one store."""

    def __init__(self):
        self.sound, self.faulty = {}, None  # file -> _Checked; (what was checked, _Checked, the modules below it)
        self.texts = frozenset()            # the names of TEXT_INTRINSICS that some module uses
        self.naming = {}                    # digest of a text with such a word -> those that it uses
        self.joined = {}                    # file -> (the lists that were joined, the Declarations, the result)

    def borrow_opening(self, store, source, stop):
        """Share checked parts with a new entry, keeping its relocation cursors private."""
        for path, module in store.modules.items():
            if stop is not None and stop(): raise Superseded
            held = source.sound.get(str(path))
            if held is None or held.module.graph_version is not module.graph_version: continue
            part = self.sound[str(path)] = copy(held)
            part.module = module
        self.texts = source.texts
        self.naming = source.naming.copy()

    def _texts(self, store, stop):
        # Keep names for the current text of each file, dropping past edits
        # even when this turn ultimately needs a whole-program index.
        previous, self.naming = self.naming, {}
        found = set()
        for path, held in store.held.items():
            if held[3].isdisjoint(TEXT_INTRINSICS): continue
            if held[2] in previous:
                self.naming[held[2]] = previous[held[2]]
            elif held[2] not in self.naming:
                if stop is not None and stop(): raise Superseded
                parsed = store.parsed_helpers.get(path) if isinstance(store, _CaptureStore) else None
                names = parsed[1] if parsed is not None and parsed[0] == held[2] else None
                if names is None and store.parse_cache is not None:
                    names = store.parse_cache.cached_error_text_uses(path, held[2])
                if names is None:
                    names = error_text_uses(ModuleStore._parse(store, path))
                self.naming[held[2]] = frozenset(names)
            found |= self.naming[held[2]]
        return frozenset(found)

    def _still_faulty(self, store, path):
        """The part of a faulty module, if neither it nor a module below it has been checked again. The store keeps no such module."""
        if self.faulty is None or self.faulty[0] != (path, store.texts[path], store.targets[path][1]): return None
        _, held, below = self.faulty
        return held if all(store.modules.get(other) is module for other, module in zip(held.reach, below)) else None

    def _recheck(self, store, path, expected, stop, sources):
        """Build a missing part separately, as for an open document with a lazy index."""
        sink = _Sink(sources, str(path), self.texts)
        unit = ModuleUnit(store, path, ModuleStore._parse(store, path))
        try:
            program = unit.discover(path)
            with sink.checking(stop), unit.own_passes(program):
                checker, found = unit.check(program, index_sink=sink)
        except (Fault, WholeProgram, RecursionError): raise NeedsWhole from None
        # The store said something else, or the check ended before the bodies: then the ordinary one leaves out all bodies.
        if [d.code for d in found] != expected or not sink.reached_bodies: raise NeedsWhole
        generic = checker.program is not program
        return sink, sink.forms(program, generic), generic, tuple(unit.adopted)

    def entry_definition(self, store, file, offset, stop, sources):
        """One external function call resolved by the entry's own body check.

        No dependency can import the entry, so none can contribute another
        body at this site. Leave declarations, import lists and ambiguous
        sites to the normal join. Never infer a target from the spelling.
        """
        if self.faulty: return None
        if stop is not None and stop(): raise Superseded
        if isinstance(store, OpeningStore) and store.opening is not None:
            self.texts = self._texts(store, stop)
            store.take_opening(sources, entry_only=True)
            if not self.texts.isdisjoint(store.captured[store.entry][0].missing_texts):
                return None  # The full join rechecks the affected declaration.
        captured = store.captured.get(store.entry) if store.captured else None
        if captured is None:
            self.texts = self._texts(store, stop)
            captured = self._recheck(store, store.entry, [], stop, sources)
            sink = captured[0]
            del sink.nodes, sink.early
            # A following references request can consume this same part.
            # Like reference captures, it lasts at most until the next refresh.
            store.captured = {store.entry: captured}
        sink, _, generic, _ = captured
        if self.texts and not generic: return None
        source = sink.sources[file]
        sites = {(start, end, target) for start, end, _, target in sink.occurrences.get(file, ())
                 if start <= offset <= end}
        if len(sites) != 1: return None
        start, end, target = sites.pop()
        if (target is None or target[0] == file or not start or source[start - 1] != "."
                or source[end:end + 1] != "("):
            return None
        for path in store.modules[store.entry].direct:
            if str(path) != target[0]: continue
            module = store.modules[path]
            if module.source != store.texts[path]: return None
            with sink.checking(stop):
                if any(fn.kind == "fn" and sink.site(fn.token, fn.value) == target for fn in module.forms.values()):
                    return target
        return None

    def _dependency_helpers(self, captured):
        sink, forms, generic, reach = captured
        completed = self._helper_forms(sink, forms)
        if completed is not None: return sink, completed, generic, reach

    def _helper_forms(self, sink, forms):
        """Complete a dependency's captured declarations for this graph.

        A generated error helper has no source body. Its only binding and
        uses are the synthetic parameter at the enum token. If that token
        can map to a real occurrence, let the checker record it as usual.
        """
        declared = {node.value for node in forms[FAULTY]}
        extra = []
        for enum in forms[FAULTY]:
            if not enum.attrs.get("error_enum"): continue
            for text in TEXT_INTRINSICS:
                if text not in self.texts or text_function(text, enum.value) in declared: continue
                helper = text_declaration(text, enum)
                if any(sink.site(param.token, param.value) for param in helper.attrs["params"]):
                    return None
                extra.append(_outside(helper))
        # As in _Sink.forms, generic functions use their early headers.
        # Plain programs with text helpers require whole analysis below.
        return tuple(nodes + extra for nodes in forms) if extra else forms

    def _check(self, later, path, module, declarations, expected, stop, below):
        """Obtain the part with the same checks on its dependencies in either case."""
        file, store = str(path), later.store
        captured = store.captured.pop(path, None) if store.captured else None
        if captured is None and isinstance(store, OpeningStore) and path == store.entry and store.prior_entry:
            prior, changed, text, nodes = store.prior_entry
            if self.texts.isdisjoint(prior[0].missing_texts):
                # Entry is visited last. All current dependencies are known.
                # Reconstruct the previous part, then apply the same proof
                # used after an edit of an already indexed project.
                prior[0].sources = {**later.texts, changed: text}
                try:
                    # The prior dependency was captured before the importer
                    # added program-wide error helpers. Compare its hovers
                    # with the same generated headers as the current graph.
                    if self.texts and any(node.attrs.get("error_enum") for node in nodes[FAULTY]):
                        with prior[0].checking(stop):
                            nodes = self._helper_forms(prior[0], nodes)
                        if nodes is None: raise NeedsWhole
                    old = {**declarations, changed: Declarations(changed, text, nodes)}
                    held = self._part(file, module, old, stop, prior)
                    # Included variants keep source tokens on the entry's
                    # own nodes. Preserve their lines and columns as well as
                    # offsets by requiring identical text through every name.
                    last = max((end for items in held.part.included
                                for _, end, _, _ in items.get(changed, ())), default=0)
                    if last and text[:last + 1] != later.texts[changed][:last + 1]: raise NeedsWhole
                    current = {**declarations, file: held.own}
                    moved = held.part.moved(current, (GENERIC, PLAIN))
                    return _Checked(module, moved, held.own, held.generic, held.reach)
                except NeedsWhole:
                    pass  # The entry must be checked against the new positions.
        # Only now do we know the helpers used by the last importer.
        if captured is not None and not self.texts.isdisjoint(captured[0].missing_texts):
            # Opening and workspace scans capture dependency spans before
            # later importers have declared all their error text helpers.
            # Complete only headers here. A visible generated binding or a
            # missing entry helper still needs the actual body check.
            if path != store.entry and store.found is None:
                with captured[0].checking(stop):
                    captured = self._dependency_helpers(captured)
            else:
                captured = None
        if captured is None or store.found is not None:
            captured = self._recheck(store, path, expected, stop, later.texts)
        below(captured[3])
        return self._part(file, module, declarations, stop, captured)

    @staticmethod
    def _part(file, module, declarations, stop, captured):
        sink, forms, generic, reach = captured
        own = Declarations(file, sink.sources[file], forms)
        declarations[file] = own
        reads = {}
        for source, items in sink.occurrences.items():
            for target in {site[0] for _, _, _, site in items if site is not None}:
                reads.setdefault(target, set()).add(source)
        used = sink.occurrences.keys() | reads.keys()
        included = []
        for form, nodes in enumerate(own.nodes):
            # An included variant stands where the other enum declares it.
            # Identical forms share the same ordered declaration list.
            if form and nodes is own.nodes[form - 1]:
                included.append(included[-1])
                continue
            external = [node for node in nodes if node.children
                        and any(sink._file(member.token) != file for member in node.children)]
            if not external:
                included.append({})
                continue
            made = SymbolIndex(sink.sources)
            made.stop = stop
            Server._index_declarations(SimpleNamespace(children=external), made)
            included.append({name: items for name, items in made.occurrences.items() if name != file})
        used.update(*included)
        if not used <= declarations.keys(): raise NeedsWhole
        part = Part(sink.occurrences, sink.closures, {name: declarations[name] for name in used}, included, reads)
        return _Checked(module, part, own, generic, reach)

    def index(self, store, later, stop):
        """The ModuleIndex of the state that the store checked last."""
        if stop is not None and stop(): raise Superseded
        found, faulty = store.found, None
        if found is not None:
            if found.stage not in {"found", "lower"}: raise NeedsWhole
            faulty = found.path
        declarations, checked, parts = {}, [], []
        forms = (GENERIC, PLAIN) if found is None else (FAULTY,)
        if isinstance(store, OpeningStore): store.take_opening(later.texts)
        texts = self._texts(store, stop)
        if texts != self.texts:
            # Only _Sink.declared consults the graph-wide helper set during
            # a module check, and only for that module's own error enums.
            # Importers still validate every referenced declaration below.
            self.sound = {file: held for file, held in self.sound.items()
                          if not any(node.attrs.get("error_enum") for node in held.own.nodes[FAULTY])}
            self.faulty, self.texts = None, texts

        problem = self.faulty

        def below(reach):
            for path in reach:
                if str(path) not in declarations: one(path)

        def one(path):
            nonlocal problem
            if stop is not None and stop(): raise Superseded
            file, module = str(path), store.modules.get(path)
            if path == faulty: held = self._still_faulty(store, path)
            else:
                held = self.sound.get(file)
                if held is not None and held.module is not module: held = None
            if held is not None:
                below(held.reach)
                declarations[file] = held.own
                try: now = held.now.moved(declarations, forms)
                except NeedsWhole:
                    try: now = held.part.moved(declarations, forms)
                    except NeedsWhole: held = None
            if held is None:
                if path == faulty:
                    expected = [d.code for d in found.diagnostics] if found.stage == "found" else []
                    held = self._check(later, path, None, declarations, expected, stop, below)
                    problem = (path, store.texts[path], store.targets[path][1]), held, [store.modules[other] for other in held.reach]
                else:
                    # For its importers a faulty module stands there as it was, with the places that it had.
                    if faulty is not None and faulty in module.reach: raise NeedsWhole
                    held = self._check(later, path, module, declarations, [], stop, below)
                now = held.now
            declarations[file] = held.own
            checked.append(held)
            parts.append(now)
        # The imports of a faulty entry may not be those that it had.
        if faulty != store.entry: below(store.modules[store.entry].reach)
        one(store.entry)
        # Commit new parts and relocated spans together. A cancelled walk
        # must not leave the next request looking at half of an edit.
        if stop is not None and stop(): raise Superseded
        for held, now in zip(checked, parts):
            held.now = now
            if held.module is not None: self.sound[held.own.file] = held
        self.faulty = problem
        self.sound = {file: held for file, held in self.sound.items() if file in declarations}
        # A query may skip this file, so discard its previous declaration
        # forms here instead of waiting for the next join to replace them.
        self.joined = {file: held for file, held in self.joined.items()
                       if file in declarations and held[1] is declarations[file]}
        form = GENERIC if any(held.generic for held in checked) else PLAIN
        # Without generic types a fault anywhere, or a text function that is not in use, changes what the end of the check does.
        if form == PLAIN and (found is not None or self.texts): raise NeedsWhole
        if found is not None: form = FAULTY
        return ModuleIndex(later, self.joined, parts, [held.own for held in checked], form)


def _once(items):
    """items without repetitions of the whole sequence: a declaration that is checked twice in the same way says the same twice."""
    count = len(items)
    if len(set(items)) == count: return items
    for size in range(1, count // 2 + 1):
        if count % size == 0 and items[0] == items[size] and items == items[:size] * (count // size): return items[:size]
    return items


def _join(lists, starts):
    """(occurrences in an order in which the ordinary index has them, those of declarations on which the parts differ)."""
    if len(lists) < 2: return [*lists[0]] if lists else [], []
    parts, result, mixed = {}, [], []
    for items in lists:
        own = {}
        for item in items: own.setdefault(bisect_right(starts, item[0]), []).append(item)
        for number, held in own.items(): parts.setdefault(number, []).append(held)
    for held in parts.values():
        if len(held) > 1:
            held = [_once(items) for items in held]
            if any(items != held[0] for items in held):
                mixed += dict.fromkeys(item for items in held for item in items)
                continue
        result += held[0]
    return result, mixed


class ModuleIndex(SymbolIndex):
    """The SymbolIndex of parts. What it does not have as a SymbolIndex has it raises NeedsWhole."""

    def __init__(self, later, joined, parts, declarations, form):
        self.later, self.sources, self._joined, self._parts, self._form = later, later.sources, joined, parts, form
        self._declarations = {held.file: held for held in declarations}
        self._files, self._resolved, self._named, self._imports = {}, {}, None, {}
        self._selected, self._contributors = {}, None

    def __getattr__(self, name):
        if name.startswith("__"): raise AttributeError(name)
        if name in {"field_sites", "variant_sites", "documented"}:
            source = "functions" if name == "documented" else name
            found = set().union(*(getattr(held.index(self._form), source) for held in self._declarations.values()))
            setattr(self, name, found)
            return found
        raise NeedsWhole(self.later)

    def nodes(self): return [node for held in self._declarations.values() for node in held.nodes[self._form]]

    def _named_nodes(self, index):
        if self._named is None: self._named = Server._importable(self.nodes(), index)
        return self._named

    def _may_list_imports(self, file):
        own = self._declarations.get(file)
        return own is None or own.has_import_list or own.text != self.sources[file]

    def _parts_for(self, file):
        # A definition and its target need no extra index. Wider reference
        # queries would otherwise walk every part twice per file. Group
        # the remaining contributors in check order, including parts that
        # only contribute a copied enum variant in this file.
        if self._contributors is None:
            if len(self._files) < 2: return self._parts
            groups = {}
            for part in self._parts:
                for source in part.files:
                    if source not in self._files:
                        groups.setdefault(source, []).append(part)
                for source in part.included[self._form]:
                    if source not in self._files and source not in part.files:
                        groups.setdefault(source, []).append(part)
            self._contributors = groups
        return self._contributors.get(file, ())

    def _of(self, file):
        if file not in self._files:
            own = self._declarations.get(file)
            parts = self._parts_for(file)
            lists = [part.files[file] for part in parts if file in part.files]
            held = self._joined.get(file)
            if held is None or held[1] is not own or len(held[0]) != len(lists) or any(a is not b for a, b in zip(held[0], lists)):
                held = self._joined[file] = lists, own, _join(lists, own.starts if own else ())
            items, mixed = held[2]
            imports = self._import_items(file) if self._may_list_imports(file) else ()
            declared = own.index(self._form).occurrences.get(file, ()) if own else ()
            included = [item for part in parts for item in part.included[self._form].get(file, ())]
            self._files[file] = [*items, *declared, *included, *imports], mixed
            if self._contributors is not None: self._contributors.pop(file, None)
        return self._files[file]

    def _import_items(self, file):
        """The occurrences of the import lists of a file, resolved once for this index."""
        if file not in self._imports:
            imports = SymbolIndex(self.sources)
            Server._index_import_lists(file, self._named_nodes, imports, self._selected)
            self._imports[file] = imports.occurrences.get(file, ())
        return self._imports[file]

    def at(self, file, offset):
        items, mixed = self._of(file)
        found = [item for item in items if item[0] <= offset <= item[1]]
        copies = [item for item in mixed if item[0] <= offset <= item[1]]
        if not found and not copies: return None
        size = min(end - start for start, end, *_ in (*found, *copies))
        found, copies = ([item for item in held if item[1] - item[0] == size] for held in (found, copies))
        if not copies: return found[0]
        if len({*found, *copies}) > 1: raise NeedsWhole(self.later)
        return copies[0]

    def uses(self, declaring_file=None):
        # The checker records every resolved target in Part.reads, including
        # generic copies in another file. Declarations and included variants
        # point at themselves. Import lists are resolved separately in _of.
        if declaring_file is not None:
            candidates = {declaring_file}
            for part in self._parts:
                candidates.update(part.reads.get(declaring_file, ()))
        for file in self.sources:
            if declaring_file is not None and file not in candidates:
                if not self._may_list_imports(file): continue
                own = self._declarations.get(file)
                if own is not None and own.text == self.sources[file]:
                    # No part reads declaring_file from here, and this
                    # file's declarations and included variants stay in
                    # it. Only its import lists can name another file, so
                    # skip joining and indexing the rest of the document.
                    # They come last in _of, so the order is unchanged.
                    if file not in self._files:
                        items = self._import_items(file)
                        if items: yield file, items
                        continue
            items, mixed = self._of(file)
            if mixed: yield file, [*items, *mixed]
            elif items: yield file, items

    def listed(self, file):
        items, mixed = self._of(file)
        if mixed: raise NeedsWhole(self.later)
        return items

    def closure_at(self, file, offset):
        found = dict.fromkeys((*where[1:], text) for part in self._parts for where, text in part.closures.items()
                              if where[0] == file and where[1] <= offset <= where[2])
        if len(found) > 1: raise NeedsWhole(self.later)
        return next(((*held, None) for held in found), None)


class ModuleAnalysis(Analysis):
    """The Analysis of a state whose index comes from parts."""
    loaded = True

    def __init__(self, later, index):
        self.later = later
        super().__init__(later.sources, None, index, later.grouped)

    @property
    def program(self): raise NeedsWhole(self.later)
    @program.setter
    def program(self, value): pass

    def declarations(self): return self.index.nodes()

    def _faulty(self): return any(self.grouped.values())  # then nothing is lowered

    def retained_check(self, path, line, column):
        if self._faulty(): return None
        raise NeedsWhole(self.later)

    def effect_documentation(self, site):
        if self._faulty() or site not in self.index.documented: return None
        raise NeedsWhole(self.later)


class _MovedIndex:
    """Only plain occurrences move. Requests for declaration trees need fresh tokens."""

    def __init__(self, later, occurrences, file, delta):
        self.later = later
        self.occurrences = {}
        for path, spans in occurrences.items():
            offset = delta if path == file else 0
            moved = self.occurrences[path] = []
            for start, end, hover, target in spans:
                if target and target[0] == file:
                    target = file, target[1] + delta, target[2] + delta
                moved.append((start + offset, end + offset, hover, target))

    at = SymbolIndex.at
    uses = SymbolIndex.uses

    def __getattr__(self, name):
        if name.startswith("__"): raise AttributeError(name)
        raise NeedsWhole(self.later)


class LeadingLines(Later):
    """A successful open importer after complete comment lines moved a dependency."""

    def __init__(self, path, loader, digests, analyse, previous, file, delta):
        self.path, self.analyse = path, analyse
        self.texts = self.sources = loader.sources
        self.digests = dict(digests)
        self.grouped = {path: []}
        self.loaded, self.audit, self.ownership, self.whole = True, True, False, False
        self.made = ModuleAnalysis(self, _MovedIndex(self, previous.index.occurrences, file, delta))
