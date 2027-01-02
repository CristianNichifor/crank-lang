"""Check each module of a program against the interfaces of its imports.

docs/design/module-interfaces-design.md, slice D. The check of a module sees its own
source and declarations taken from interfaces (semantics/module_interface.py), where a
function has facts in place of its body. The tree of another module is not there to read.

A store lives in one process and belongs to one entry file. It keeps a module while its
source, its import targets and everything it used of other interfaces stay the same.

A store only ever answers "no fault", with the warnings. Any fault or construct that needs the whole
program sends the program through the ordinary check, whose diagnostics are the answer. A store of a
session also answers for one faulty module (module_faults.py).
"""
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO, TextIOWrapper
import os
from pathlib import Path
import re

from crank_lang.frontend.error_handlers import TEXT_INTRINSICS
from crank_lang.frontend.frontend import Fault, RAW_POINTER_TYPES, VOID, in_source_order, _NATIVE_ONLY_SPELLINGS, _TASK_FORMS_PARSED
from crank_lang.frontend.modules import ModuleLoader, _resolved_builtin_module_name, module_owners, COLLECTION_ROOTS, COMPILER_MODULES, _BUNDLED_FOLDERS, _parse_module
from crank_lang.frontend.target_files import asked, file_target
from crank_lang.incremental.module_unit import CheckedModule, ModuleUnit, WholeProgram
from crank_lang.ir.ir import lower
from crank_lang.ir.stable_names import module_names
from crank_lang.semantics.drop_calls import PROGRAM_START
from crank_lang.semantics.host_uses import Libraries, join_library_uses

# Without one of these in the text of a module or of one below it, some passes over its unit have nothing to find.
WORDS = (*_NATIVE_ONLY_SPELLINGS, *TEXT_INTRINSICS, PROGRAM_START)
_COMMENT = re.compile(r"//[^\n]*")
IMPORT_DEPTH_LIMIT = 128  # Same boundary as ModuleLoader.visit, with the entry at depth zero.
SPARE_FILES = 64  # files that a store of a session may remember besides twice those of the program
# own fn: which closures a call reaches follows from the whole program.
_WHOLE = re.compile(r"\b(own\s+fn|closure_in)\b")
# C: symbols must agree across modules, and a pointer has another form in the whole program.
_FOREIGN = {"foreign", "c_export", "c_layout", "callback"}
# Spellings that a module beside a C import must not name. One table for every file of every request.
_POINTER_WORDS = tuple(sorted(RAW_POINTER_TYPES | {"CFn", "NativeAllocator"}))
_POINTER_MODULES = frozenset({"base:ptr", "base:c"})


def source_words(source):
    """Refine the native-only filter once per text, before importers inherit it."""
    words = frozenset(word for word in WORDS if word in source)
    if words.isdisjoint(_NATIVE_ONLY_SPELLINGS): return words
    # Formatter sources name the language inside strings. A single such
    # module would trigger an evidence walk in every importer. The lexer
    # keeps quotes and comment markers, including quotes around "base:c".
    # No token crosses a newline, so scan just the lines with candidates.
    from crank_lang.frontend.frontend import _SPELLINGS
    native = words.intersection(_NATIVE_ONLY_SPELLINGS)
    for word in native:
        start = 0
        while (hit := source.find(word, start)) >= 0:
            left = source.rfind("\n", 0, hit) + 1
            right = source.find("\n", hit)
            if right == -1: right = len(source)
            # Bound extra token storage on a very long generated line.
            if right - left > 65536: return words
            if not native.isdisjoint(_SPELLINGS.findall(source, left, right)): return words
            start = right + 1
    return words - native


def _value_interface(node, *, importing, slices=False, records=None):
    """Check admissibility before adaptation, and again on the kept IR.

    Linked watch can admit slices and the entry's own C value layouts.
    The ordinary checker validates declarations, symbols, calls and loans.
    """
    from crank_lang.frontend.c_interop import c_scalar, foreign_slice

    attrs = node.attrs
    mark = "foreign" if importing else "c_export"
    if node.kind != "fn" or _FOREIGN.intersection(attrs) != {mark}: return False
    if importing and (node.children or attrs.get("foreign_abi") != "C"): return False
    if any(attrs.get(key) for key in ("using", "constraints", "bounds", "mut_return")): return False
    def value(ty):
        return c_scalar(ty) or (records is not None and ty.name in records and not ty.args
                                and ty.elem is None and ty.size is None)
    if not (value(attrs["return"]) or importing and attrs["return"] == VOID): return False
    for param in attrs["params"]:
        if param.attrs.get("comptime") or param.attrs.get("readonly"): return False
        ty = param.attrs["type"]
        if importing and slices and foreign_slice(ty, records or {}): continue
        if param.attrs.get("mutable") or not value(ty): return False
    return True


def _entry_layouts(nodes, imports, *, exported=False):
    """C symbols and value layouts fully visible to the entry checker.

    The checker validates the actual signatures after expansion of aliases
    and adaptation of a leading Host. Only admit layouts that cannot need
    pointer erasure or a layout declared in another module.
    """
    from crank_lang.frontend.c_interop import c_field_type, c_records_of, c_scalar

    records = {}
    for node in nodes:
        marks = _FOREIGN.intersection(node.attrs)
        if node.kind == "fn" and marks == {"c_export"}:
            exported = True
        elif node.kind == "type" and marks == {"c_layout"} and not node.attrs.get("c_opaque"):
            records[node.value] = node
        else:
            return None
    for record in records.values():
        for field in record.children:
            ty = c_field_type(field)
            while ty.name == "array" and ty.elem is not None: ty = ty.elem
            if not c_scalar(ty) and (ty.args or ty.elem is not None or ty.name not in records): return None
    # Without an export every declared layout must be reachable through
    # an import. A scalar provider cannot admit a stray record.
    if not exported and records:
        if any(node.kind != "fn" for node in imports): return None
        if len(c_records_of(imports, records)) != len(records): return None
    return records


def _names_word(word, source):
    # The plain scan is far cheaper than the expression, and nearly every source ends there.
    return word in source and re.search(rf"\b{word}\b", source) is not None


def _check_linked_tokens(source, tasks):
    """Keep foreign pointers and task creation on the whole-program path.

    A comment in base:task names CFn. Stripping // by regex would also
    strip real pointers following a string containing // on the same line.
    Use the frontend lexer only for modules with candidate spellings.
    """
    from crank_lang.frontend.frontend import lex
    if not tasks and not any(_names_word(name, source) for name in _POINTER_WORDS): return
    tokens, diagnostics = lex(source)
    if diagnostics: raise WholeProgram("C interface")
    words = [token.text for token in tokens if token.kind not in {"space", "nl", "comment"}]
    if tasks and "task" not in words: raise WholeProgram("C interface")
    for i, word in enumerate(words):
        if word in _POINTER_WORDS: raise WholeProgram("C interface")
        if not tasks: continue
        # core:io can poll an existing token without spawning a worker.
        # Other task and clock forms still need global reachability checks.
        if word in {"spawn", "task_scope", "time"}: raise WholeProgram("C interface")
        if word == "task" and (words[i + 1] != "." or words[i + 2] not in {"Cancel", "Error", "check"}):
            raise WholeProgram("C interface")


@dataclass
class Checked:
    diagnostics: list
    warnings: list
    modules: list        # files checked in this call, dependencies first
    whole: str | None    # why the whole program was checked, or None


class ModuleStore:
    unit_type = ModuleUnit
    # Fixed for the store lifetime because unchanged files skip parsing.
    library_name = None  # prefix for C exports, validated by the build command
    scalar_exports = False
    entry_exports = False
    scalar_imports = False
    slice_imports = False
    record_imports = False
    dependency_imports = False
    dependency_records = False  # private C value layouts of a dependency, for its own imports
    manifest_inputs = False
    c_inputs = ()
    _has_imports = False
    # Optional source of private syntax trees. A hit also replays the
    # parser's task marker for this file. Imports are always resolved anew.
    parse_cache = None
    _declaration_owners = None  # checked module -> name index, only during check_modules
    keep_lowered = None  # program_join.Keeping: then each module keeps its lowered program, to be joined

    def __init__(self, entry):
        self.entry = Path(entry).resolve()
        self.numbers, self.files = {self.entry: 0}, [self.entry]
        self.modules, self.named, self.permissions = {}, None, None
        self.transitive = False
        self._consulted_roots = False
        self._request_loader = None
        self.modules_checked = False  # whether the current request finished without a fault
        self._linked_tokens = {}  # path -> last text digest and task marker admitted for C imports
        self.tasks = set()  # files parsed here that use a form of task.* or time.*
        self._owners = None, None  # ordered roots and resolved imports, unambiguous file owners
        self._library_uses = None, None  # (graph version, file owners), uses by library
        self.keeps_calls = False  # whether the modules were checked under a table of permissions
        self._names, self.checked_names = None, ()  # now, and those that the modules were checked with
        self._named_from = None, None  # the files and imports of the last start, and the names made from them
        self.held = {}  # file -> (digest of its bytes, its text, digest of the text, the words of WORDS in it), as last read

    def exists(self, path):
        """Whether there is a source of this name. An editor also has buffers."""
        return path.is_file()

    def number(self, path):
        """A module keeps its number, so the names in an interface stay the same when imports change."""
        if path not in self.numbers:
            self.numbers[path] = len(self.files)
            self.files.append(path)
            self._names = None
        return self.numbers[path]

    def names(self):
        if self._names is None: self._names = module_names(tuple(self.files), self.entry, self.imports)
        return self._names

    def check(self):
        """Check the program as its files are now."""
        try: return self.check_modules()
        except WholeProgram as reason: return self._check_whole(str(reason))

    def check_modules(self):
        """The same without the ordinary check: WholeProgram with a reason when only that one can answer."""
        self.modules_checked = False
        self._declaration_owners = {}
        if self.keep_lowered: self.keep_lowered.spans.clear()
        self._has_imports, self.c_inputs = False, ()
        self.sources, self.done, self.active, self.rechecked = {}, set(), [], []
        self.parsed, self.imports, self.texts, self.targets, self.digests = {}, [], {}, {}, {}
        self.real, self.folders = {}, {}  # file, folder as spelled -> without links, for this request alone
        try:
            self._start()
            # Checking can discover imports that have no source spelling:
            # the prelude and error enums of builtins. Keep their previous
            # text until _read_unnamed has compared the current bytes too.
            try: self.module(self.entry)
            finally: self.held = {path: self.held[path] for path in self.sources}
            return self.finished()
        except Fault as fault: raise WholeProgram(fault.diagnostic.code) from fault
        except RecursionError: raise WholeProgram("nesting") from None
        finally:
            self._declaration_owners = self._request_loader = None

    def finished(self):
        """The answer once every module was checked."""
        self._whole_program_rules()
        warnings = [found for path in (*self.modules[self.entry].reach, self.entry) for found in self.modules[path].warnings]
        checked = Checked([], in_source_order(warnings), self.rechecked, None)
        self.modules_checked = True
        return checked

    def crowded(self):
        """Whether a session should start another store: this one remembers too many files that are not in the program."""
        return len(self.files) > 2 * len(self.modules) + SPARE_FILES

    def check_resident(self):
        """check_modules() for a store that a session keeps: what the program does not import any more goes."""
        found = self.check_modules()
        self.keep_reached()
        return found

    def keep_reached(self): self.modules = {path: self.modules[path] for path in (*self.modules[self.entry].reach, self.entry)}

    def _check_whole(self, reason):
        loader = ModuleLoader()
        loader.library_name = self.library_name
        try:
            program = loader.discover(self.entry)
            checker, diagnostics = loader.check(program)
            if not diagnostics: lower(checker)
        except Fault as fault: return Checked(fault.diagnostics, [], self.rechecked, reason)
        return Checked(diagnostics, checker.warnings, self.rechecked, reason)

    def _start(self):
        """Find every import below the entry before the first check: the names of modules follow from all of them."""
        loader = self._request_loader = ModuleLoader()
        loader._entry = self.entry
        if not self.exists(self.entry): raise WholeProgram("no entry")
        # A failed graph can become valid when a dependency manifest changes.
        # Editors need the mode even when this request cannot publish a check.
        try: permissions = loader.load_permissions(None)
        finally: self.transitive = loader.transitive
        # Only a check under a table keeps who calls what.
        if permissions is not None and not self.keeps_calls: self.modules.clear()
        if permissions is None:
            self._library_uses = self._owners = None, None
        self.permissions, self.keeps_calls = permissions, permissions is not None
        # Permission parsing already resolved this request's collection roots,
        # including project and command-line overrides. Use the same paths for
        # import resolution and pin checks without reading the manifest again.
        if permissions is not None:
            loader._named_collections = {name: Path(root) for name, root in permissions.roots}
        self.named = loader.named_collections()
        self._consulted_roots = self.transitive
        pending, seen = [self.entry], set()
        while pending:
            path = pending.pop()
            if path in seen: continue
            seen.add(path)
            found = self._read(path, loader)
            # The number of a module is part of the C name of its layouts,
            # so number files in the order that ModuleLoader visits them.
            pending += reversed([*found]) if self.dependency_records else found
            self.number(path)
        self.check_pins()
        # Names follow from the files and the imports alone, so they stay while both do.
        read = len(self.files), [found[:3] for found in self.imports]
        self._names = self._named_from[1] if self._named_from[0] == read else None
        self._named_from = read, self.names()
        # An interface holds the names of modules, so a new name makes it another one.
        if self.names()[:len(self.checked_names)] != self.checked_names: self.modules.clear()
        self.checked_names = self.names()
        if self.keep_lowered: self.keep_lowered.started(self)

    def source_collections(self):
        """The roots fresh lowering would attach to this request, even on a full module hit."""
        if not self._consulted_roots: return ()
        return tuple((name, str(root)) for name, root in self.named.items())

    def check_pins(self):
        """crank.lock and allow-unsafe hold for a check from the cache too: E802 and E805 send it to the whole check."""
        from crank_lang.frontend.lockfile import check_pinned, pinned_roots
        brought = []
        imports = self.imports
        if self.manifest_inputs and pinned_roots(self.named):
            # The first import of each named root supplies its diagnostic
            # token. Match ModuleLoader.visit's depth-first source order
            # without changing module numbers or the resident graph.
            outgoing = {}
            for edge in imports: outgoing.setdefault(edge[0], []).append(edge)
            imports, seen, pending = [], {self.entry}, list(reversed(outgoing.get(self.entry, ())))
            while pending:
                edge = pending.pop()
                imports.append(edge)
                if edge[2] not in seen:
                    seen.add(edge[2])
                    pending.extend(reversed(outgoing.get(edge[2], ())))
        self.lock_sha256 = check_pinned(self.entry, imports, self.named,
                                        {str(path): source for path, source in self.sources.items()}, self.digests,
                                        c_inputs=brought)
        if brought:
            if not self.manifest_inputs or self.permissions is not None:
                raise WholeProgram("C interface")
            self.c_inputs = tuple(brought)

    def admits_import(self, node, records=None):
        return _value_interface(node, importing=True, slices=self.slice_imports, records=records)

    def _admits_dependency(self, interface):
        """Whether the C declarations of a module below the entry can stay in that module."""
        if not (self.dependency_imports and self.scalar_imports): return False
        declarations = [node for node in interface if "foreign" in node.attrs]
        local = [node for node in interface if "foreign" not in node.attrs]
        layouts = None
        if local:
            # Exports and importable layouts belong to more than one module.
            if (not (self.record_imports and self.dependency_records)
                    or any("c_export" in node.attrs or node.attrs.get("export") for node in local)):
                return False
            layouts = _entry_layouts(local, declarations)
            if layouts is None: return False
        return all(self.admits_import(node, layouts) for node in declarations)

    def _known_imports(self, path):
        """A previous check that can supply this file's import syntax only."""
        return self.modules.get(path)

    def _read(self, path, loader):
        asked(path)
        if not self.exists(path): raise WholeProgram("missing module")
        # The files of one module are compared with each other (E299), and a unit sees one of them.
        if file_target(path): raise WholeProgram("file for one target")
        source, text = self._text(path)
        known = self._known_imports(path)
        interface = None
        if known is not None and known.source == text: spellings = known.spellings
        else:
            # Both alternatives in _WHOLE require one of these literal
            # spellings. Leave word boundaries and whitespace to the regex.
            if ("own" in source or "closure_in" in source) and _WHOLE.search(source):
                if found := _WHOLE.search(_COMMENT.sub("", source)): raise WholeProgram(found[1])
            program = self.parsed[path] = self._parse(path)
            if self.keep_lowered is not None and "cancel_after" in source:
                # A deadline in one module changes the lowering of task helpers in every module.
                from crank_lang.frontend.task_forms import _sets_deadline
                if _sets_deadline(program): raise WholeProgram("task deadline")
            interface = [node for node in program.children if not _FOREIGN.isdisjoint(node.attrs)]
            if interface:
                # The permission walk starts at main and tests, so it
                # cannot cover C callers. Exports stay local to the entry,
                # and a layout to the module that declares it.
                if self.permissions is not None: raise WholeProgram("C interface")
                if path != self.entry:
                    if not self._admits_dependency(interface): raise WholeProgram("C interface")
                elif self.entry_exports:
                    declarations = [node for node in interface if "foreign" in node.attrs]
                    if declarations and not self.scalar_imports: raise WholeProgram("C interface")
                    local = [node for node in interface if "foreign" not in node.attrs]
                    layouts = _entry_layouts(local, declarations if self.record_imports else ())
                    if layouts is None or not all(self.admits_import(node, layouts if self.record_imports else None)
                                                  for node in declarations):
                        raise WholeProgram("C interface")
                elif not (self.scalar_exports or self.scalar_imports) or not all(
                        _value_interface(node, importing=self.scalar_imports, slices=self.slice_imports) for node in interface):
                    raise WholeProgram("C interface")
            spellings = [(loader.import_parts(node)[0], node.token) for node in program.children if node.kind == "import"]
        if self.scalar_imports:
            # One foreign declaration affects pointer erasure and task
            # reachability in the entire graph, even on warm modules read
            # before the module introducing that declaration.
            if not self._has_imports and (path == self.entry or self.dependency_imports):
                self._has_imports = (bool(known.lowered.foreign_functions) if interface is None
                                     else any("foreign" in node.attrs for node in interface))
                if self._has_imports:
                    for earlier, (names, _) in self.targets.items():
                        self._check_foreign_uses(earlier, names)
            if self._has_imports: self._check_foreign_uses(path, spellings)
        return self._follow(path, spellings, loader)

    def _check_foreign_uses(self, path, spellings):
        if any(name in _POINTER_MODULES for name, _ in spellings): raise WholeProgram("C interface")
        key = self.texts[path], path in self.tasks
        if self._linked_tokens.get(path) != key:
            _check_linked_tokens(self.sources[path], path in self.tasks)
            self._linked_tokens[path] = key

    def _follow(self, path, spellings, loader):
        # Links and files may have changed since the last request, so every import is resolved again.
        targets = {}
        for name, _ in spellings:
            # Selective imports can name one module several times. Resolve it
            # once here and keep every site in the ordered import list below.
            if name in targets or name in COMPILER_MODULES: continue
            # Reused spellings bypass parse_import. A collection may since have
            # disappeared, and only the ordinary loader has every import token.
            if ":" in name:
                collection = name.partition(":")[0]
                if collection not in COLLECTION_ROOTS:
                    if collection not in self.named: raise WholeProgram("E291")
                    self._consulted_roots = True
            targets[name] = self._file(loader.resolve_import(path, name))
        self.targets[path] = spellings, targets
        self.imports += [(path, name, targets[name], token) for name, token in spellings if name in targets]
        return targets.values()

    def _text(self, path):
        """(text, its digest) of a file, which is always read."""
        # Discovery here can visit imports in a different order than the whole loader.
        try: held = self.held[path] = self.read_file(path)
        except (OSError, UnicodeError) as error: raise WholeProgram("source unreadable") from error
        self.digests[str(path)] = "sha256:" + held[0]
        self.sources[path], self.texts[path] = pair = held[1:3]
        return pair

    def read_file(self, path):
        """What held keeps of a file as it is now. Bytes read before need no second decoding."""
        raw = path.read_bytes()
        digest = sha256(raw).hexdigest()
        held = self.held.get(path)
        if held is not None and held[0] == digest: return held
        with TextIOWrapper(BytesIO(raw)) as stream:
            source = stream.read()
            # UTF-8 without newline translation has the same byte and
            # source identities. Keep distinct digests for translated text.
            unchanged = stream.encoding in ("utf-8", "UTF-8") and stream.newlines in (None, "\n")
        if held is not None and held[1] == source:
            # A change in line endings affects pins but not parsed text.
            return digest, held[1], held[2], held[3]
        text_digest = digest if unchanged else sha256(source.encode()).hexdigest()
        return digest, source, text_digest, source_words(source)

    def _file(self, path):
        """path.resolve(), with one search for links per folder and request, as the object that stands for it here."""
        found = self.real.get(path)
        if found is None:
            name = path.name
            if os.name == "posix" and name not in {"", ".."} and path.is_absolute():
                folder = os.path.dirname(str(path))
                if folder not in self.folders: self.folders[folder] = os.path.realpath(folder)
                spelled = os.path.join(self.folders[folder], name)
                if not os.path.islink(spelled): found = Path(spelled)
            if found is None: found = path.resolve()
            number = self.numbers.get(found)
            if number is not None: found = self.files[number]  # it knows its hash
            self.real[path] = found
        return found

    def _parse(self, path):
        self.tasks.discard(path)
        before, _TASK_FORMS_PARSED[0] = _TASK_FORMS_PARSED[0], False
        try:
            program = None if self.parse_cache is None else self.parse_cache.for_store(path, self.texts[path])
            if program is None:
                if self.keep_lowered:
                    program = self.keep_lowered.parse(path, self.sources[path])
                else:
                    program = _parse_module(path, self.sources[path])
            if _TASK_FORMS_PARSED[0]: self.tasks.add(path)
        finally: _TASK_FORMS_PARSED[0] = _TASK_FORMS_PARSED[0] or before
        return program

    def module(self, path):
        """The checked module of a file, from before if nothing it used has changed."""
        if path in self.done: return self.modules[path]
        if path in self.active: raise WholeProgram("import cycle")
        if path not in self.texts: self._read_unnamed(path)
        self.active.append(path)
        try:
            known = self.modules.get(path)
            if known is None or not self._current(known): self._check(path)
        finally: self.active.pop()
        self.done.add(path)
        return self.modules[path]

    def _read_unnamed(self, path, loader=None):
        """A module that no import names: the prelude, or the one with the error enum of a builtin."""
        if _resolved_builtin_module_name(path) is None: raise WholeProgram("unnamed module")
        # Implicit imports can share dependencies with explicit imports.
        # Reuse this check's resolutions, including the target-file probes.
        if loader is None: loader = self._request_loader
        if loader is None:
            loader = ModuleLoader()
            loader._entry = self.entry
        for target in self._read(path, loader):
            if target not in self.texts: self._read_unnamed(target, loader)

    def _current(self, known):
        return known.source == self.texts[known.path] and known.targets == self.targets[known.path][1] and self._current_below(known)

    def _current_below(self, known):
        """Whether everything that a module used of others is as it was."""
        # A current dependency may have removed one of the files it used to reach.
        versions = []
        for path in known.direct:
            if path not in self.modules and path not in self.texts and not self.exists(path): return False
            versions.append(self.module(path).graph_version)
        versions = tuple(versions)
        if versions == known.direct_versions:
            # FaultStore can stand in for changed text with the old module.
            return all(self.texts[path] == text for path, text in known.warned.items())
        # The ordered union depends only on the direct paths and their
        # reach tuples. Rebuild it when one of those tuples changes or
        # when reading a module without this information from disk.
        direct_reach = tuple(self.modules[path].reach for path in known.direct)
        if direct_reach != known.direct_reach:
            reach = tuple(dict.fromkeys(below for path in known.direct for below in (*self.modules[path].reach, path)))
            if reach != known.reach: return False
            known.direct_reach = direct_reach
        # A warning in a copy of a generic function has its place in the file of that function.
        if any(self.texts[path] != text for path, text in known.warned.items()): return False
        # Even with identical reach, any transitive dependency may have
        # been checked again and supplied different declarations.
        # A failed comparison may already have updated part of known.used.
        known.direct_versions = None
        for path in known.reach:
            current = self.modules[path]
            if known.used[path] is not current and not known.reads_the_same(path, current): return False
        known.direct_versions = versions
        known.graph_version = object()
        return True

    def _check(self, path):
        program = self.parsed.pop(path, None) or self._parse(path)
        known = self.modules.pop(path, None)
        module = CheckedModule(path, self.texts[path], *self.targets[path])
        module.tasks = path in self.tasks
        unit = self.unit_type(self, path, program)
        if self.keep_lowered and known is not None:
            unit.previous_selection = known.kept.selection
        try: (self.keep_lowered or module).check(*(module, unit) if self.keep_lowered else (unit,), self.permissions is not None)
        except Fault as fault: return self.refused(module, unit, known, fault)
        module.warned = self._warned(path, module)
        self.modules[path] = module
        self.rechecked.append(str(path))

    def _warned(self, path, module):
        """file with a warning of this module -> its text digest, in the order of (path, *reach)."""
        # Nearly every module has no warning, and a cold request checks every
        # module: read the files of the warnings once, not once per reached file.
        files = {found.token.file for found in module.warnings}
        if not files: return {}
        return {held: self.texts[held] for held in (path, *module.reach) if str(held) in files}

    def refused(self, module, unit, known, fault):
        """What to do about a fault of a module, which was known as it was before."""
        raise fault

    def _whole_program_rules(self):
        """What no single module can see. Modules without a C symbol or an own fn leave two such rules.

        A chain of copies without end (E183) is not one: it starts in an ordinary function, and the unit
        of that function compiles every generic body of the chain."""
        modules = [self.modules[path] for path in (*self.modules[self.entry].reach, self.entry)]
        # ModuleLoader.visit checks depth before skipping a visited module.
        # Replay that order, including implicit imports, even when every
        # interface was reused or the scheduler checked dependencies first.
        if len(modules) > IMPORT_DEPTH_LIMIT:
            seen, pending = set(), [(self.entry, 0)]
            while pending:
                path, depth = pending.pop()
                if depth > IMPORT_DEPTH_LIMIT: raise WholeProgram("import nesting")
                if path in seen: continue
                seen.add(path)
                pending.extend((child, depth + 1) for child in reversed(self.modules[path].direct))
        # A task holds the arenas that callers pass to the function around it (E172), so which function
        # passes which arena matters. Without an arena in the program there is nothing to hold.
        if any(module.asks_arenas for module in modules) and any(module.makes_arenas for module in modules): raise WholeProgram("arena of a task")
        if self.permissions is not None:
            # One time.cancel_after makes every task.check of the program read the clock.
            arms = [_names_word("cancel_after", self.sources[module.path]) for module in modules]
            if any(arms) and any(not armed and re.search(r"\btask\s*\.\s*check\b", self.sources[module.path]) for armed, module in zip(arms, modules)):
                raise WholeProgram("deadline under permissions")
            self._enforce(modules)

    def _enforce(self, modules):
        """The rules of [permissions]: what the reachable code of each library answers for must be on its line."""
        # Ownership follows the resolved import edges, including any discovered
        # while checking builtins. A private edit changes tokens and graph
        # versions but usually leaves these inputs alone. Keep root order for
        # equal-depth ties and exact path spellings for string-keyed lookups.
        identity = (str(self.entry), tuple((name, str(root)) for name, root in self.named.items()),
                    tuple((str(source), name, str(target)) for source, name, target, _ in self.imports))
        previous, owners = self._owners
        if identity != previous:
            owners, unclear = module_owners(self.entry, self.imports, self.named)
            if unclear: raise WholeProgram("permissions")
            self._owners = identity, owners
        # A manifest edit may reassign files without changing any source.
        # Cache only the joined uses, never whether the current limits allow them.
        key = self.modules[self.entry].graph_version, owners
        previous, joined = self._library_uses
        if key != previous:
            calls = {module.path: module.calls for module in modules}
            joined = join_library_uses(calls, self.entry, Libraries(owners, _BUNDLED_FOLDERS))
            self._library_uses = key, joined
        limits = dict(self.permissions.limits)
        for library, uses in joined.items():
            if not uses <= set(limits.get(library, ())): raise WholeProgram("permissions")
