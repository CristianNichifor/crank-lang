"""Check each module of a program against the interfaces of its imports.

docs/design/module-interfaces-design.md, slice D. The check of a module sees its own
source and declarations taken from interfaces (semantics/module_interface.py), where a
function has facts in place of its body. The tree of another module is not there to read.

A store lives in one process and belongs to one entry file. It keeps a module while its
source, its import targets and everything it used of other interfaces stay the same.

A store only ever answers "no fault", with the warnings. Any fault or construct that needs the whole
program sends the program through the ordinary check, whose diagnostics are the answer.
"""
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
import re

from crank_lang.frontend.frontend import Fault, Node, StaticTable, Ty, in_source_order
from crank_lang.frontend.modules import ModuleLoader, builtin_module_name, module_owners, parse_import, COMPILER_MODULES, _BUNDLED_FOLDERS, _parse_module
from crank_lang.ir.ir import lower
from crank_lang.ir.stable_names import module_names
from crank_lang.semantics.affine import MAX_SPECIALIZATIONS, Affine
from crank_lang.semantics.host_uses import Libraries, join_library_uses
from crank_lang.semantics.interface_facts import BORROW, EFFECTS
from crank_lang.semantics.module_interface import DECLARED, Interface, digest

_COMMENT = re.compile(r"//[^\n]*")
# own fn: which closures a call reaches follows from the whole program. spawn: the batches read the
# bodies of callees.
_WHOLE = re.compile(r"\b(own\s+fn|closure_in|spawn)\b")
# C: symbols must agree across modules, and a pointer has another form in the whole program.
_FOREIGN = {"foreign", "c_export", "c_layout", "callback"}
_NUMBERED = re.compile(r"@\w+|m\d+__\w+")
_FACTS = (DECLARED, BORROW, EFFECTS)


class WholeProgram(Exception):
    """Why this program cannot be checked one module at a time."""


@dataclass
class Checked:
    diagnostics: list
    warnings: list
    modules: list        # files checked in this call, dependencies first
    whole: str | None    # why the whole program was checked, or None


@dataclass
class _Module:
    path: Path
    source: str                 # digest
    targets: dict               # import as written -> file
    interface: Interface = None
    tables: dict = field(default_factory=dict)  # what ModuleLoader.visit leaves for importers
    reach: tuple = ()           # every module below this one, dependencies first
    named: frozenset = frozenset()  # those that an import names, as against read for one enum
    used: dict = field(default_factory=dict)    # module -> what was used of it: digest
    items: dict = field(default_factory=dict)   # module -> the declarations taken from it
    direct: tuple = ()          # the modules it asked for itself
    spellings: list = field(default_factory=list)  # its imports as written, with their tokens
    hashes: dict = field(default_factory=dict)  # declaration -> digest of its form and facts
    mentions: dict = field(default_factory=dict)  # declaration -> names in it
    surface: str = ""           # digest of what importers see without naming a declaration
    traits: str = ""            # digest of the traits and implementations
    warned: dict = field(default_factory=dict)  # file with a warning of this module -> its source digest


def names_in(value):
    """Every name of a declaration of some module in a tree."""
    found, pending = set(), [value]
    while pending:
        part = pending.pop()
        if isinstance(part, str):
            if "__" in part or "@" in part: found.add(part); found.update(_NUMBERED.findall(part))
        elif isinstance(part, Node): pending += (part.value, *part.attrs.values(), *part.children)
        elif isinstance(part, Ty): pending += (part.name, part.elem, part.size, *part.args)
        elif isinstance(part, (list, tuple, set, frozenset)): pending += part
        elif isinstance(part, dict): pending += (*part, *part.values())
        elif isinstance(part, Affine): pending += part.symbols
        elif isinstance(part, StaticTable) and part.key is not None: found.add(part.key)
    return found


class _Unit(ModuleLoader):
    """Loads one module. An import gives the tables of its interface and no tree."""

    def __init__(self, store, module, program):
        super().__init__(parse_cache=self)
        self.store, self.module, self.program = store, module, program
        self.number, self.files = store.number(module.path), store.files
        self._entry, self._named_collections = store.entry, store.named
        self.adopted, self.named, self.asked = {}, set(), []

    collect_identities = False

    def parse(self, path, source): return self.program
    def module_number(self, path): return self.number
    def read_source(self, path): return self.store.sources[path]

    def visit(self, path, entry=False, import_token=None):
        path = self.real(path)
        if path == self.module.path and path not in self.modules:
            return super().visit(path, entry=self.number == 0, import_token=import_token)
        self.asked.append(path)
        known = self.store.module(path)
        for below in (*known.reach, path): self._adopt(self.store.modules[below])
        return self.modules[path]

    def _adopt(self, module):
        if module.path in self.adopted: return
        self.adopted[module.path] = module
        tables = module.tables
        for name in ("modules", "exported_constants", "exported_aliases", "core_only"): getattr(self, name)[module.path] = tables[name]
        for name in ("type_operands", "runtime_arity", "trait_table", "type_spellings"): getattr(self, name).update(tables[name])
        self.enums |= tables["enums"]
        self.distinct_types |= tables["distinct_types"]
        if tables["host_symbols"] is not None: self.host_symbols = tables["host_symbols"]

    def discover(self, path, implicit_modules=()):
        self.trait_table = {}
        self.visit(path)
        self.adapt_entry()
        own = self.units
        direct = [*(file for _, _, file, _ in self.imports), *self.unnamed_imports]
        for file in direct: self.named |= {file, *self.store.modules[file].named}
        self.taken = self._reached(own)
        units = [form for module in self.adopted.values() for form in self._forms(module)]
        program = Node("program", own[0].token if own else self.program.token, children=[*units, *own])
        if any(node.attrs.get("type_params") for node in program.children): program.attrs["type_spellings"] = self.type_spellings
        program.attrs["module_names"] = self.store.names()
        return program

    def _forms(self, module):
        from crank_lang.frontend.frontend import clone_ast
        return [clone_ast(module.interface.forms[name]) for name in module.interface.forms if name in self.taken]

    def _reached(self, own):
        """The declarations of other modules that this one can reach, by name or through an implementation."""
        owner, traits = {}, []
        for module in self.adopted.values():
            for name, form in module.interface.forms.items():
                owner[name] = module
                if "constant" in form.attrs: owner[form.attrs["constant"].key] = module
                if module.path in self.named and ("trait_impl" in form.attrs or "trait_dispatch" in form.attrs): traits.append((name, form))
        found, pending = set(), [*names_in(own)]
        # The compiler looks these up by itself, for the faults of builtins.
        pending += [name for module in self.adopted.values() for name, form in module.interface.forms.items() if form.attrs.get("error_enum")]
        def close():
            while pending:
                name = pending.pop()
                if name in found: continue
                found.add(name)
                if name in owner: pending.extend(owner[name].mentions.get(name, ()))
        close()
        waiting = traits
        while True:
            left = []
            for name, form in waiting:
                tag = form.attrs.get("trait_impl") or form.attrs["trait_dispatch"]
                # A trait of base: may be meant by an operator, a loop or the end of a scope, without its name.
                wanted = tag[0] in found or self._shipped(tag[0])
                if "trait_impl" in form.attrs and wanted:
                    from crank_lang.frontend.traits import impl_self_type
                    wanted = all(held in found for held in names_in(impl_self_type(form)) if held in owner)
                if wanted: pending.append(name)
                else: left.append((name, form))
            if not pending: break
            waiting = left
            close()
        return {owner[name].interface.constant_names.get(name, name) for name in found if name in owner}

    def _shipped(self, trait):
        from crank_lang.frontend.modules import trait_module
        return trait in self.trait_table and trait_module(self.trait_table[trait]) is not None

    def check(self, program, **options):
        # Only what has facts stands without a body.
        imported = {name: facts for module in self.adopted.values() for name, facts in module.interface.imported.items() if name in self.taken}
        options["imported"] = imported
        return super().check(program, **options)


class ModuleStore:
    def __init__(self, entry):
        self.entry = Path(entry).resolve()
        self.numbers, self.files = {self.entry: 0}, [self.entry]
        self.modules, self.named, self.permissions = {}, None, None
        self._names = None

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
        self.sources, self.done, self.active, self.rechecked = {}, set(), [], []
        self.parsed, self.imports, self.texts, self.targets = {}, [], {}, {}
        try:
            self._start()
            self.module(self.entry)
            self._whole_program_rules()
            warnings = [found for path in (*self.modules[self.entry].reach, self.entry) for found in self.modules[path].interface.warnings]
            return Checked([], in_source_order(warnings), self.rechecked, None)
        except WholeProgram as reason: return self._check_whole(str(reason))
        except Fault as fault: return self._check_whole(fault.diagnostic.code)
        except RecursionError: return self._check_whole("nesting")

    def _check_whole(self, reason):
        loader = ModuleLoader()
        try:
            program = loader.discover(self.entry)
            checker, diagnostics = loader.check(program)
            if not diagnostics: lower(checker)
        except Fault as fault: return Checked([fault.diagnostic], [], self.rechecked, reason)
        return Checked(diagnostics, checker.warnings, self.rechecked, reason)

    def _start(self):
        """Find every import below the entry before the first check: the names of modules follow from all of them."""
        loader = ModuleLoader()
        loader._entry = self.entry
        if not self.entry.is_file(): raise WholeProgram("no entry")
        permissions = loader.load_permissions(None)
        # Only a check under a table keeps who calls what.
        if permissions is not None and self.permissions is None: self.modules.clear()
        self.permissions = permissions
        self.named = loader.named_collections()
        before = self._names
        pending, seen = [self.entry], set()
        while pending:
            path = pending.pop()
            if path in seen: continue
            seen.add(path)
            pending += self._read(path, loader)
        self._names = None
        # An interface holds the names of modules, so a new name makes it another one.
        if before is not None and self.names()[:len(before)] != before: self.modules.clear()

    def _read(self, path, loader):
        if not path.is_file(): raise WholeProgram("missing module")
        source = self.sources[path] = path.read_text()
        text = self.texts[path] = sha256(source.encode()).hexdigest()
        known = self.modules.get(path)
        if known is not None and known.source == text: spellings = known.spellings
        else:
            if found := _WHOLE.search(_COMMENT.sub("", source)): raise WholeProgram(found[1])
            program = self.parsed[path] = _parse_module(path, source)
            if any(_FOREIGN & node.attrs.keys() for node in program.children): raise WholeProgram("C interface")
            spellings = [(parse_import(node, loader.named_collections)[0], node.token) for node in program.children if node.kind == "import"]
        targets = {name: loader.resolve_import(path, name).resolve() for name, _ in spellings if name not in COMPILER_MODULES}
        self.targets[path] = spellings, targets
        self.imports += [(path, name, targets[name], token) for name, token in spellings if name in targets]
        return targets.values()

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

    def _read_unnamed(self, path):
        """A module that no import names: the prelude, or the one with the error enum of a builtin."""
        if builtin_module_name(path) is None: raise WholeProgram("unnamed module")
        loader = ModuleLoader()
        loader._entry = self.entry
        for target in self._read(path, loader):
            if target not in self.texts: self._read_unnamed(target)

    def _current(self, known):
        if known.source != self.texts[known.path] or known.targets != self.targets[known.path][1]: return False
        for path in known.reach:
            if path not in self.modules and path not in self.texts and not path.is_file(): return False
            self.module(path)
        reach = tuple(dict.fromkeys(below for path in known.direct for below in (*self.modules[path].reach, path)))
        # A warning in a copy of a generic function has its place in the file of that function.
        if any(self.texts[path] != text for path, text in known.warned.items()): return False
        return reach == known.reach and all(self._use(known, path, names) == known.used[path] for path, names in known.items.items())

    def _use(self, known, path, names):
        other = self.modules[path]
        return digest([other.surface if path in known.direct else "", other.traits, [other.hashes.get(name) for name in sorted(names)]])

    def _check(self, path):
        program = self.parsed.pop(path, None) or _parse_module(path, self.sources[path])
        spellings, targets = self.targets[path]
        module = _Module(path, self.texts[path], targets, spellings=spellings)
        self.modules.pop(path, None)
        unit = _Unit(self, module, program)
        interface = module.interface = Interface(path, unit)
        self._keep(module, unit)
        self.modules[path] = module
        self.rechecked.append(str(path))

    def _keep(self, module, unit):
        path, interface = module.path, module.interface
        below = [held.tables for held in unit.adopted.values()]
        def mine(table, name): return table.keys() - {key for tables in below for key in tables[name]}
        module.tables = {name: getattr(unit, name)[path] for name in ("modules", "exported_constants", "exported_aliases", "core_only")}
        for name in ("type_operands", "runtime_arity", "type_spellings"): module.tables[name] = {key: getattr(unit, name)[key] for key in mine(getattr(unit, name), name)}
        module.tables["trait_table"] = {trait: {method: interface.forms[node.value] for method, node in unit.trait_table[trait].items() if node.value in interface.forms}
                                        for trait in mine(unit.trait_table, "trait_table")}
        module.tables["enums"] = {name for name in unit.enums if not any(name in tables["enums"] for tables in below)}
        module.tables["distinct_types"] = {name for name in unit.distinct_types if not any(name in tables["distinct_types"] for tables in below)}
        module.tables["host_symbols"] = unit.host_symbols if hasattr(unit, "host_symbols") and not any(tables["host_symbols"] is not None for tables in below) else None
        module.reach, module.named = tuple(unit.adopted), frozenset(unit.named)
        module.direct = tuple(dict.fromkeys(held for held in unit.asked if held != path))
        interface.constant_names = {form.attrs["constant"].key: name for name, form in interface.forms.items() if "constant" in form.attrs}
        module.mentions = {name: names_in(form) for name, form in interface.forms.items()}
        module.mentions |= {key: {name} for key, name in interface.constant_names.items()}
        stable = {name: interface._stable(name) for name in interface.forms}
        module.hashes = {name: digest([interface.items[stable[name]].get(group) for group in _FACTS]) for name in interface.forms}
        values = [interface.data(module.tables[name]) for name in ("exported_constants", "exported_aliases")]
        module.surface = digest([sorted(module.tables["modules"]), sorted(module.tables["core_only"]), values])
        module.traits = digest(sorted([stable[name], module.hashes[name]] for name, form in interface.forms.items() if "trait_impl" in form.attrs or "trait_dispatch" in form.attrs))
        module.items = {held.path: frozenset(unit.taken & held.interface.forms.keys()) for held in unit.adopted.values()}
        module.warned = {held: self.texts[held] for held in (path, *module.reach) if any(found.token.file == str(held) for found in interface.warnings)}
        module.used = {held: self._use(module, held, names) for held, names in module.items.items()}

    def _whole_program_rules(self):
        """What no single module can see. Modules without a C symbol, a spawn or an own fn leave two such rules."""
        interfaces = {path: self.modules[path].interface for path in (*self.modules[self.entry].reach, self.entry)}
        if self.permissions is not None: self._enforce({path: interface.calls for path, interface in interfaces.items()})
        copies = [interface.copies for interface in interfaces.values()]
        closures = {}
        for held in copies:
            for name, count in held["closures"].items(): closures[name] = closures.get(name, 0) + count
        if max(len(set().union(*(held[kind] for held in copies))) for kind in ("functions", "data")) > MAX_SPECIALIZATIONS or any(
                count > MAX_SPECIALIZATIONS for count in closures.values()):
            raise WholeProgram("specialisations")

    def _enforce(self, calls):
        """The rules of [permissions]: what the reachable code of each library answers for must be on its line."""
        owners, unclear = module_owners(self.entry, self.imports, self.named)
        if unclear: raise WholeProgram("permissions")
        limits = dict(self.permissions.limits)
        for library, uses in join_library_uses(calls, self.entry, Libraries(owners, _BUNDLED_FOLDERS)).items():
            if not uses <= set(limits.get(library, ())): raise WholeProgram("permissions")
