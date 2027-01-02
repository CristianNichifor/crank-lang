"""One module, checked against the interfaces of its imports, and what its importers then read of it.

Nothing here is made for a reader before it asks: a digest is only needed when a module has been
checked again, so the first check of a program makes none.
"""
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from functools import cached_property
import re

from crank_lang.frontend.frontend import Fault, Node, StaticTable, Token, Ty, entry_place, is_host, _ERROR_INCLUDE_PARSED, _ERROR_TEXT_PARSED, _NATIVE_ONLY_SPELLINGS, _TASK_FORMS_PARSED
from crank_lang.frontend.error_handlers import TEXT_INTRINSICS
from crank_lang.frontend.modules import ModuleLoader, trait_module, _BUNDLED_FOLDERS
from crank_lang.frontend.traits import impl_self_type
from crank_lang.ir.ir import _lower_owned_fresh
from crank_lang.ir.stable_names import StableNames
from crank_lang.semantics.affine import Affine
from crank_lang.semantics.arena_provenance import summaries_without_allocators
from crank_lang.semantics.drop_calls import PROGRAM_START, program_starters
from crank_lang.semantics.host_uses import HostUses, module_calls
from crank_lang.semantics.interface_facts import ImportedFunction, allocator_facts, borrow_facts
from crank_lang.semantics.module_interface import DECLARATIONS, PlainData, compiled_by_importers, digest, without_body


class WholeProgram(Exception):
    """Why this program cannot be checked one module at a time."""


_NUMBERED = re.compile(r"@\w+|m\d+__\w+")


def names_in(value):
    """Every name of a declaration of some module in a tree."""
    # Hashing a Ty walks its nested types. Equal types can also mention
    # different names in cancelled affine terms. Only skip the same object.
    found, types, pending = set(), {}, [value]
    pop, push, extend = pending.pop, pending.append, pending.extend
    while pending:
        part = pop()
        kind = part.__class__
        if kind is str:
            if ("__" in part or "@" in part) and part not in found: found.add(part); found.update(_NUMBERED.findall(part))
        elif kind is Node:
            # A bare local name cannot mention an imported declaration.
            # Keep composite values and generated names on the normal walk.
            item = part.value
            if item is not None and (item.__class__ is not str or "__" in item or "@" in item): push(item)
            if part.children: extend(part.children)
            if not part.attrs: continue
            for held in part.attrs.values():
                # Most attributes are flags, or a type that is already known.
                if held is None or held is True or held is False: continue
                if held.__class__ is not Ty or id(held) not in types: push(held)
        elif kind is Ty:
            key = id(part)
            if key in types: continue
            types[key] = part
            if "__" in part.name or "@" in part.name: push(part.name)
            if part.elem is not None: push(part.elem)
            if part.size is not None: push(part.size)
            if part.args: extend(part.args)
        elif kind is list or kind is tuple or kind is set or kind is frozenset: extend(part)
        elif kind is dict: extend(part); extend(part.values())
        elif kind is Affine: extend(part.symbols)
        elif kind is StaticTable: found.add(part.key) if part.key is not None else push(part.ty)
    return found


_SHARED = frozenset({str, int, bool, type(None), float, bytes, Token, Ty, Affine, StaticTable})  # copying them keeps the object


def copy_form(value):
    """A copy of a parsed declaration, for a checker to write into. No node occurs twice in one, which spares clone_ast's record of them."""
    kind = value.__class__
    if kind is Node:
        item = value.value if value.value.__class__ in _SHARED else copy_form(value.value)
        # A generic body is copied again for every importer check. Copy bare
        # names and literals here, still giving the checker fresh containers.
        children = [
            Node(child.kind, child.token, child.value, [], {})
            if child.__class__ is Node and not child.children and not child.attrs and child.value.__class__ in _SHARED
            else copy_form(child)
            for child in value.children
        ] if value.children else []
        held_attrs = value.attrs
        if held_attrs:
            # Most attributes are flags, names and types, which the copy
            # shares. Take the dictionary whole, in its order, and replace
            # only what a checker could write into.
            attrs = held_attrs.copy()
            for key, held in held_attrs.items():
                if held.__class__ not in _SHARED: attrs[key] = copy_form(held)
        else: attrs = {}
        return Node(value.kind, value.token, item, children, attrs)
    if kind in _SHARED: return value
    if kind is tuple:
        # A tuple of shared values cannot be written into: every importer
        # may hold the same one.
        for held in value:
            if held.__class__ not in _SHARED: break
        else: return value
        return tuple([held if held.__class__ in _SHARED else copy_form(held) for held in value])
    if kind is list:
        return [held if held.__class__ in _SHARED else copy_form(held) for held in value]
    if kind is dict: return {key: held if held.__class__ in _SHARED else copy_form(held) for key, held in value.items()}
    return deepcopy(value)


_COMPARED_AS_DATA = frozenset({"exported_constants", "exported_aliases", "trait_table"})  # in surface and forms
_BY_DECLARATION = frozenset({"type_operands", "runtime_arity", "type_spellings"})


class CheckedModule(PlainData):
    """A module without a fault."""

    # The immutable reach tuples whose ordered union gave reach. A module
    # loaded from disk or a worker establishes this on its first comparison.
    direct_reach = None
    direct_versions = None

    @cached_property
    def graph_version(self):
        """Identity of this module and every module below it, local to the store.

        Replace it after accepting a changed dependency, even if its interface
        was equivalent here. Another importer may use different declarations.
        """
        return object()

    def __init__(self, path, source, spellings, targets):
        self.path, self.source = path, source   # source is a digest
        self.spellings, self.targets = spellings, targets  # its imports as written, with their tokens, and their files
        self.placed, self.nodes = {}, {}
        # For importers: declarations as they go into a program, names in them, facts of functions.
        self.forms, self.mentions, self.imported = {}, {}, {}
        self.constant_names = {}                # key of a constant -> its name
        # Methods of traits -> (the trait, for an implementation the names in the type that has it). Enums that name errors.
        self.implementations, self.error_enums, self.hosts = {}, [], []  # hosts: the Host record, in its module
        self.tables = {}                        # what ModuleLoader.visit leaves for importers
        self.reach = self.direct = ()           # every module below this one, dependencies first; those it asked for itself
        self.named = frozenset()                # those that an import names, as against read for one enum
        self.used, self.items = {}, {}          # module below -> itself as it was; the declarations taken from it
        self.warnings, self.warned = [], {}     # file with a warning -> its source digest
        self.calls = {}                         # host_uses.module_calls, under a table of permissions
        self.tasks = False                      # whether it uses a form of task.* or time.*
        self.makes_arenas = self.asks_arenas = False  # for the arenas of tasks, module_store._whole_program_rules
        self._digests, self._declarations = {}, {}

    def check(self, unit, permissions):
        program = unit.discover(self.path)
        # The names of its own declarations have no module in front, wherever the module stands.
        names = program.attrs["module_names"]
        self.names, self.files = StableNames((*names[:unit.number], "", *names[unit.number + 1:])), [str(file) for file in unit.files]
        self.nodes = {node.value: node for node in program.children if node.kind in DECLARATIONS and node.attrs.get("module_id") == unit.number}
        # No module imports the entry. The checker writes into the nodes, so the forms are made before it runs.
        if unit.number: self._declare(unit)
        with unit.own_passes(program):
            unit.stage = "check"
            checker, diagnostics = unit.check(program)
            if diagnostics:
                self.warnings, unit.stage = checker.warnings, "found"
                fault = Fault(diagnostics[0].code, "", diagnostics[0].token)
                fault.diagnostic, fault.more = diagnostics[0], tuple(diagnostics[1:])
                raise fault
            unit.stage = "lower"
            keeping = unit.store.keep_lowered
            checker.include_tests = not unit.number and (keeping is None or keeping.include_tests)
            self.analysed = [name for name, form in self.forms.items() if form.kind == "fn" and not compiled_by_importers(form) and not form.attrs.get("trait_dispatch")]
            # The forms kept for importers are copies, so lowering may consume the trees of this unit.
            # Kept modules are joined (program_join.py), so no two of them may number a binding alike.
            if unit.store.keep_lowered: checker.first_binding = (unit.number + 1) << 32
            try: ir = _lower_owned_fresh(checker, _observe=self._observe)
            except Fault:
                self.warnings = checker.warnings
                raise
        self._infer(ir, permissions, program_starters(ir) if self.analysed and unit._spells((PROGRAM_START,)) else ())
        self.warnings = checker.warnings
        # The interpreter, which crank check asks last, refuses these programs by their whole tree.
        if ir.source_native_only_token is not None:
            # Hosted watches can keep private scalar C declarations in
            # their defining module. An importer that copied one (e.g. for
            # a generic body) still needs whole-program checking.
            if not (unit.store.scalar_imports and unit.store.keep_lowered
                    and (not unit.number or unit.store.dependency_imports)
                    and all(fn.attrs.get("module_id") == unit.number for fn in ir.foreign_functions.values())
                    and any(fn.token == ir.source_native_only_token for fn in ir.foreign_functions.values())):
                raise WholeProgram("native only")
        self.asks_arenas = bool(unit.number) and not ir.arena_parameters.isdisjoint(self.nodes)
        self.keep(unit)
        if unit.store.keep_lowered: self.lowered, self.checker = ir, checker  # read by program_join.check_kept, never written
        del self.nodes, self.analysed, self.memory, self.brands

    def _declare(self, unit):
        """The exported declarations, and the private ones that those refer to."""
        full_mentions, unit.full_mentions = unit.full_mentions, {}
        pending = list(unit.modules[self.path].values())
        pending += [name for name, node in self.nodes.items() if "trait_impl" in node.attrs]
        traits = dict(unit.trait_table)
        constants = {node.attrs["constant"].key: name for name, node in self.nodes.items() if "constant" in node.attrs}
        pending += names_in([unit.exported_constants[self.path], unit.exported_aliases[self.path]])
        while pending:
            name = pending.pop()
            # A bound or qualified call in an exported generic can refer to
            # a private trait. Its identity names a table, not a declaration.
            # Retain its dispatchers without exporting the trait itself.
            if name in traits:
                pending.extend(method.value for method in traits.pop(name).values())
                continue
            name = constants.get(name, name)
            if name not in self.nodes or name in self.forms: continue
            node = self.nodes[name]
            # What data() leaves out is gone, but for positions and the spelling of fields, which only messages show.
            form = self.forms[name] = copy_form(node if compiled_by_importers(node) else without_body(node))
            # without_body shares the attributes, but a clone has its own.
            for key in ("declaration_id", "export", "export_core"): form.attrs.pop(key, None)
            captured = full_mentions.get(name)
            self.mentions[name] = captured[1] if captured and captured[0] is node else names_in(form)
            pending += self.mentions[name]
            attrs = form.attrs
            if "constant" in attrs: self.constant_names[attrs["constant"].key] = name
            if "trait_impl" in attrs: self.implementations[name] = attrs["trait_impl"][0], sorted(names_in(impl_self_type(form)))
            elif "trait_dispatch" in attrs: self.implementations[name] = attrs["trait_dispatch"][0], None
            if attrs.get("error_enum"): self.error_enums.append(name)
            if is_host(form): self.hosts.append(name)

    def take(self, name):
        """A declaration for a checker to write into."""
        return copy_form(self.forms[name])

    def _observe(self, ir, provenance, brands):
        self.brands = brands
        self.makes_arenas = provenance is not None and any(summary.constructs - {"system"} for summary in provenance.summaries.values())
        self.memory = provenance.summaries if provenance is not None else summaries_without_allocators(ir, [name for name in self.analysed if name in ir.functions])

    def _infer(self, ir, permissions, starters):
        from crank_lang.frontend.key_policies import allowed_calls
        names = [name for name in self.analysed if name in ir.functions]
        allowed, brands = allowed_calls(ir, names), self.brands
        # Importers and library permissions use the same charged roots.
        if permissions:
            self.calls, host = module_calls(HostUses(ir), _BUNDLED_FOLDERS, exported=names)
        for name in names:
            origins = ir.functions[name].attrs.get("return_origins")
            if origins:
                from crank_lang.ir.descriptor_results import projection_summary
            self.imported[name] = ImportedFunction(
                None if origins is None else tuple(origins), self.memory[name], brands.requirements[name], frozenset(brands.results[name]),
                frozenset(brands.clears[name]), host[name] if permissions else (), name in allowed,
                projection_summary(ir, name) if origins else (), ir.tokens_apart.get(name, ()), name in starters)

    def keep(self, unit):
        below = [held.tables for held in unit.adopted.values()]
        def mine(table, name): return set(table).difference(*(held[name] for held in below))
        path, tables = self.path, self.tables
        for name in ("modules", "exported_constants", "exported_aliases", "core_only"): tables[name] = getattr(unit, name)[path]
        for name in ("type_operands", "runtime_arity", "type_spellings"): tables[name] = {key: getattr(unit, name)[key] for key in mine(getattr(unit, name), name)}
        tables["trait_table"] = {trait: {method: self.forms[node.value] for method, node in unit.trait_table[trait].items() if node.value in self.forms}
                                 for trait in mine(unit.trait_table, "trait_table")}
        for name in ("enums", "distinct_types"): tables[name] = getattr(unit, name).difference(*(held[name] for held in below))
        tables["host_symbols"] = unit.host_symbols if hasattr(unit, "host_symbols") and not any(held["host_symbols"] is not None for held in below) else None
        self.mentions |= {key: {name} for key, name in self.constant_names.items()}
        self.reach, self.named = tuple(unit.adopted), frozenset(unit.named)
        self.direct = tuple(dict.fromkeys(held for held in unit.asked if held != path))
        self.used = dict(unit.adopted)
        self.direct_reach = tuple(self.used[path].reach for path in self.direct)
        self.direct_versions = tuple(self.used[path].graph_version for path in self.direct)
        self.items = unit.used_forms

    def facts_of(self, name):
        """A declaration and its facts as plain data: what an importer that uses it depends on."""
        self.placed.clear()
        facts, held = self.imported.get(name), {"declared": self.data(self.forms[name])}
        if facts is None: return held
        return {**held, "borrow": self.data(borrow_facts(facts.origins, facts.memory, facts.slabs, facts.ids, facts.clears, facts.projections, facts.apart)),
                "allocator": allocator_facts(facts.memory),
                "host": list(facts.host), "key_policy": facts.key_policy, "starts_program": facts.starts_program}

    def declares_the_same(self, new):
        """Whether importers find in another check of this module the declarations of this one. What the compiler infers is left out."""
        if (self.targets, self.reach, self.direct, self.named, self.tasks) != (new.targets, new.reach, new.direct, new.named, new.tasks): return False
        if self.forms.keys() != new.forms.keys() or self.surface != new.surface: return False
        if any(getattr(self, name) != getattr(new, name) for name in ("constant_names", "implementations", "error_enums", "hosts")): return False
        if any(self._offered(name) != new._offered(name) for name in self.tables if name not in _COMPARED_AS_DATA): return False
        return all(self._declared(name) == new._declared(name) for name in self.forms)

    def _offered(self, name):
        """A table without the private declarations that no importer can reach."""
        table = self.tables[name]
        if name in _BY_DECLARATION: return {held: table[held] for held in table if held in self.forms}
        return table.intersection(self.forms) if name in {"enums", "distinct_types"} else table

    def _declared(self, name):
        if name not in self._declarations:
            self.placed.clear()
            self._declarations[name] = self.data(self.forms[name])
        return self._declarations[name]

    def digest_of(self, name):
        if name not in self._digests: self._digests[name] = digest(self.facts_of(name)) if name in self.forms else None
        return self._digests[name]

    @cached_property
    def surface(self):
        """The digest of what an importer sees without naming a declaration."""
        self.placed.clear()
        values = [self.data(self.tables[name]) for name in ("exported_constants", "exported_aliases")]
        return digest([sorted(self.tables["modules"]), sorted(self.tables["core_only"]), values])

    @cached_property
    def traits(self):
        """The digest of the traits and implementations."""
        return digest(sorted([self.stable(name), self.digest_of(name)] for name in self.implementations))

    def reads_the_same(self, path, new):
        """Whether the module that now stands at path is for this one what it used before."""
        old = self.used[path]
        if old is new: return True
        if old.traits != new.traits or path in self.direct and old.surface != new.surface: return False
        if any(old.digest_of(name) != new.digest_of(name) for name in self.items[path]): return False
        self.used[path] = new
        return True


@dataclass(frozen=True, slots=True)
class _ImportSelection:
    """Inputs and result of one import reachability walk. No checked trees."""

    roots: frozenset
    tasks: bool
    named: frozenset
    versions: tuple
    shipped: tuple
    reached: frozenset
    providers: frozenset | None

    def matches(self, unit, roots):
        # A previously accepted interface edit may already have updated
        # CheckedModule.used. Compare with the graph at selection time.
        return (self.tasks == unit.tasks and self.named == unit.named and self.roots == roots
                and self.versions == tuple(module.graph_version for module in unit.adopted.values())
                and all(unit._shipped(trait) == answer for trait, answer in self.shipped))


class ModuleUnit(ModuleLoader):
    """Loads one module. An import gives the tables of its interface and no tree."""

    def __init__(self, store, path, program):
        super().__init__(parse_cache=self)
        self.store, self.path, self.program = store, path, program
        self.number, self.files = store.number(path), store.files
        self._entry, self._named_collections = store.entry, store.named
        # The request already parsed the spellings. Whether a resolved
        # path belongs to bundled core is also independent of the importer.
        # A later index request starts with empty tables of its own.
        if store._request_loader is not None:
            self._parsed_imports = store._request_loader._parsed_imports
            self._core_paths = store._request_loader._core_paths
        self.adopted, self.named, self.asked = {}, set(), []
        self.full_mentions = {}

    collect_identities = False
    previous_selection = selection = None
    providers = None  # set by _reached: the modules below that hold a reached declaration, or None if unknown
    stage = "load"  # then "check", which returns what it "found", and "lower"

    def parse(self, path, source): return self.program
    def module_number(self, path): return self.number
    # Discovery already read the current snapshot. A new editor buffer may
    # supply that source even when no file exists on disk yet.
    def source_exists(self, path): return path in self.store.sources
    def read_source(self, path): return self.store.sources[path]

    def real(self, path):
        # A file that this request has read stands there under its resolved path.
        return path if path in self.store.texts else super().real(path)

    def resolve_import(self, importer, module_name, token=None):
        """The file that this request already found for the import."""
        found = self.store.targets[importer][1].get(module_name) if importer in self.store.targets else None
        return found if found is not None else super().resolve_import(importer, module_name, token)

    def visit(self, path, entry=False, import_token=None):
        path = self.real(path)
        if path == self.path and path not in self.modules:
            return super().visit(path, entry=self.number == 0, import_token=import_token)
        self.asked.append(path)
        # A previous import may have brought this module and all of its
        # dependencies. Keep the direct edge above even on that path.
        if path not in self.adopted:
            known = self.store.module(path)
            for below in known.reach:
                if below not in self.adopted: self._adopt(self.store.modules[below])
            self._adopt(known)
        return self.modules[path]

    def _adopt(self, module):
        self.adopted[module.path] = module
        if any(name == "base:simd" for name, _ in module.spellings):
            self.has_simd = True
        tables = module.tables
        for name in ("modules", "exported_constants", "exported_aliases", "core_only"): getattr(self, name)[module.path] = tables[name]
        for name in ("type_operands", "runtime_arity", "trait_table", "type_spellings"): getattr(self, name).update(tables[name])
        self.enums |= tables["enums"]
        self.distinct_types |= tables["distinct_types"]
        if tables["host_symbols"] is not None: self.host_symbols = tables["host_symbols"]

    def public_names(self):
        """Those of this module: the others were checked as units of their own."""
        return frozenset(self.modules[self.path].values())

    def discover(self, path, implicit_modules=()):
        self.trait_table = {}
        try: self.visit(path)
        finally: self.release_closures()
        # Only the entry can mint a Host. Finalize the spelling filter
        # after all explicit and implicit imports have been adopted.
        if not self.number: self.adapt_entry()
        words = self.store.held[self.path][3]
        if self.adopted:
            words = words.union(*(self.store.held[file][3] for file in self.adopted))
        self._source_words = words
        own = self.units
        direct = [*(file for _, _, file, _ in self.imports), *self.unnamed_imports]
        self.named.update(direct)
        for file in direct: self.named.update(self.store.modules[file].named)
        reached = self._reached(own)
        units = self._take_imports(reached, self.providers)
        program = Node("program", own[0].token if own else self.program.token, children=[*units, *own])
        if getattr(self, "has_simd", False): program.attrs["has_simd"] = True
        if any(node.attrs.get("type_params") for node in program.children): program.attrs["type_spellings"] = self.type_spellings
        if not self.number and any(node.attrs.get("c_export") for node in own):
            from crank_lang.frontend.c_interop import c_library_name
            program.attrs["c_library"] = self.store.library_name or c_library_name(self.store.entry)
        program.attrs["made_at"] = entry_place(str(self.store.entry), own)
        if self.store.keep_lowered: self.store.keep_lowered.taken(self, program, units)
        program.attrs["module_names"] = self.store.names()
        return program

    def _take_imports(self, reached, providers=None):
        """Collect declarations, their function facts and invalidation keys together.

        Walk in declaration order. A stored module decodes a fresh copy on
        every subscript, so only read values after testing reachability.
        Even a module providing no declarations needs an entry for reuse.

        providers, from _reached, are the modules that hold a reached
        declaration: the others are passed over without a walk of their forms.
        """
        self.used_forms, self.import_facts = {}, {}
        units = []
        for module in self.adopted.values():
            used = self.used_forms[module.path] = set()
            if module.path not in providers if providers is not None else reached.isdisjoint(module.forms): continue
            for name in module.forms:
                if name not in reached: continue
                used.add(name)
                units.append(module.take(name))
                if name in module.imported: self.import_facts[name] = module.imported[name]
        return units

    def _own_names(self, own):
        """Scan bodies compiled by importers once for discovery and declaration."""
        self.full_mentions.clear()
        if not self.number: return names_in(own)  # No one imports the entry.
        remaining, found = [], set()
        for node in own:
            # The checker has not run yet. A full function form is a copy
            # of this declaration minus three metadata fields. Reuse its
            # names only if those fields cannot contribute any names.
            if (node.kind == "fn" and node.children and compiled_by_importers(node)
                    and "declaration_id" not in node.attrs
                    and type(node.attrs.get("export", False)) is bool
                    and type(node.attrs.get("export_core", False)) is bool):
                mentions = names_in(node)
                self.full_mentions[node.value] = node, mentions
                found.update(mentions)
            else:
                remaining.append(node)
        found.update(names_in(remaining))
        return found

    def _reached(self, own):
        """The declarations of other modules that this one can reach, by name or through an implementation."""
        self.tasks = tasks = self.path in self.store.tasks or any(module.tasks for module in self.adopted.values())
        if not self.adopted:
            # There is no imported declaration to select. _declare still
            # reads exported bodies to close over this file's private names.
            self.full_mentions.clear()
            self.providers = set()
            return set()
        roots = self._own_names(own)
        previous = self.previous_selection
        if previous is not None and previous.matches(self, roots):
            # _take_imports still takes fresh declarations and current facts.
            # The checker resolves captures and specializes the new caller.
            self.selection, self.providers = previous, previous.providers
            return previous.reached
        owner, waiting, single = {}, [], 0
        found, pending = set(), [*roots]
        # Multiple importers in one opening see the same finished interfaces.
        # Share only the name index, keyed by the actual checked module. The
        # order of adoption, closure and current function facts remain local.
        indexes = self.store._declaration_owners
        for module in self.adopted.values():
            index = indexes.get(module) if indexes is not None else None
            if index is None:
                index = dict.fromkeys(module.forms, module)
                if module.constant_names: index.update(dict.fromkeys(module.constant_names, module))
                if indexes is not None: indexes[module] = index
            # Count both namespaces even if a key collides within a module.
            single += len(module.forms) + len(module.constant_names)
            owner.update(index)
            if module.path in self.named: waiting += module.implementations.items()
            # The compiler looks these up by itself, for the faults of builtins.
            pending += module.error_enums
            if tasks: pending += module.hosts  # for task.parallel(host) and time.monotonic(host)
        # Reachability only grows. Wait on the first missing prerequisite,
        # then resume the holder iterator where it stopped. Neither later
        # discoveries nor an unresolved cycle need a scan of all methods.
        blocked = {}

        def require_holders(method, holders):
            for held in holders:
                if held in owner and held not in found:
                    blocked.setdefault(held, []).append((method, holders))
                    return
            pending.append(method)

        def close():
            while pending:
                name = pending.pop()
                if name in found: continue
                found.add(name)
                if name in owner: pending.extend(owner[name].mentions.get(name, ()))
                if blocked:
                    for method, holders in blocked.pop(name, ()): require_holders(method, holders)

        close()
        shipped = {}
        for name, (trait, holder) in waiting:
            if name in found: continue
            holders = iter(holder or ())
            # A base trait can be implied by an operator, a loop or the end of a scope.
            if trait not in found:
                if trait not in shipped: shipped[trait] = self._shipped(trait)
                if not shipped[trait]:
                    blocked.setdefault(trait, []).append((name, holders))
                    continue
            require_holders(name, holders)
        close()
        reached, providers = set(), set()
        for name in found:
            module = owner.get(name)
            if module is None: continue
            name = module.constant_names.get(name, name)
            reached.add(name)
            providers.add(owner.get(name, module).path)
        # Every reached declaration stands in the forms of its owner. That
        # names every module to take from only if no name has two owners.
        self.providers = providers if len(owner) == single else None
        if self.store.keep_lowered and reached:
            versions = tuple(module.graph_version for module in self.adopted.values())
            self.selection = _ImportSelection(
                frozenset(roots), tasks, frozenset(self.named), versions,
                tuple(shipped.items()), frozenset(reached),
                None if self.providers is None else frozenset(self.providers))
        return reached

    def _shipped(self, trait):
        return trait in self.trait_table and trait_module(self.trait_table[trait]) is not None

    def _spells(self, words):
        """Whether this module or a dependency could contain one of these spellings."""
        return not self._source_words.isdisjoint(words)

    @contextmanager
    def own_passes(self, program):
        """Run the passes for a form of the language if this unit can hold it, as if it were a program of its own.

        Parsing sets these flags for the whole process. A module from the cache was not parsed, so its
        forms would be missed, and a form of a module that this one does not reach asks for nothing here."""
        includes = any(part.kind == "include" for node in program.children if node.kind == "enum" for part in node.children)
        needed = (_TASK_FORMS_PARSED, self.tasks), (_ERROR_TEXT_PARSED, self._spells(TEXT_INTRINSICS)), (_ERROR_INCLUDE_PARSED, includes)
        before = [flag[0] for flag, _ in needed]
        for flag, value in needed: flag[0] = value
        try: yield
        finally:
            for (flag, value), held in zip(needed, before): flag[0] = held or value

    def check(self, program, **options):
        # Only what has facts stands without a body.
        checker, diagnostics = super().check(program, imported=self.import_facts, _owned_generic_data=True, **options)
        checker.may_be_native_only = self._spells(_NATIVE_ONLY_SPELLINGS)
        return checker, diagnostics
