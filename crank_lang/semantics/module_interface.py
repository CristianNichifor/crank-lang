"""What other modules can see of one module, without the rest of its source.

docs/design/module-interfaces-design.md, section 3. An item is a declaration with
every name resolved: the exported ones, with the body where importers compile it
themselves, and the private ones that those refer to. To an item belong the facts
that the compiler infers (interface_facts.py). It is plain data, the same
wherever the module lies, and no comment, position or order of declarations is in it.
"""
from hashlib import sha256
import json
from pathlib import Path
import re

from crank_lang.frontend.frontend import Fault, Node, StaticTable, Token, Ty, clone_ast
from crank_lang.frontend.modules import _BUNDLED_FOLDERS, ModuleLoader, builtin_module_name
from crank_lang.ir.stable_names import StableNames
from crank_lang.semantics.affine import Affine
from crank_lang.semantics.host_uses import module_calls
from crank_lang.semantics.interface_facts import BORROW, EFFECTS, EMIT, TASK, ModuleFacts, TaskFacts

FORMAT = "crank.interface.v1"
DECLARED = "declared"
GROUPS = (DECLARED, BORROW, EFFECTS, TASK, EMIT)
DECLARATIONS = {"fn", "foreign_allocator", "type", "context", "enum"}
# Where a declaration stands, and how its module spells it. Anything else that
# the parser or the loader notes on a node is part of the interface, so a new
# attribute changes hashes until it is listed here, and is never left out.
_LEFT_OUT = {"token", "body_end", "module_id", "declaration_id", "export", "export_core", "named_fields"}
# Locals that the parser and the loader make are named by their place in the source.
_PLACED = re.compile(r"(@\w*?_|\w+__(?:start|end|cursor)_)\d+(?:_\d+)?")
_WORD = re.compile(r"[\w@]+")


class Interface:
    """The interface of the module in the file path; a fault of the module is raised.

    unit is for the check of one module of a program (incremental/module_store.py): its loader gave a program
    with the declarations of other modules from their interfaces. Then the declarations and facts are also
    kept as the checker of an importer reads them, and nothing is stored for the emitters."""

    def __init__(self, path, unit=None):
        loader = ModuleLoader() if unit is None else unit
        program = loader.discover(path)
        entry = loader.real(path)
        self.module = (builtin_module_name(entry) or Path(path).stem).replace(".", ":", 1).replace(".", "/")
        number = 0 if unit is None else unit.number
        # The names of its own declarations have no module in front, wherever the module stands.
        names = program.attrs["module_names"]
        self.names = StableNames((*names[:number], "", *names[number + 1:]))
        self.files = [str(file) for file in (loader.modules if unit is None else unit.files)]
        self.package_only = loader.core_only[entry]
        self.nodes = {node.value: node for node in program.children
                      if node.kind in DECLARATIONS and node.attrs.get("module_id") == number}
        self.forms = None if unit is None else {}  # name -> the declaration without what the hashes leave out
        self.imported = {}  # name -> ImportedFunction
        self.bases = {node.value: node.children[0].attrs["type"] for node in program.children if node.kind == "type" and node.attrs.get("distinct")}
        self.public = loader.modules[entry]  # the name that importers write -> the name in this program
        self.constants, self.aliases = loader.exported_constants[entry], loader.exported_aliases[entry]
        self.placed = {}  # a generated local of the item being read -> its number there
        # The checker writes into the nodes, so the data is read before it runs.
        self.items = {}  # stable name -> group -> data
        self._declare()
        analysed = {name: node for name, node in self.nodes.items() if node.kind == "fn" and not compiled_by_importers(node)
                    and not node.attrs.get("trait_dispatch")}
        tasks = bodies = None
        if unit is None:
            tasks = TaskFacts(program)
            tasks = {name: tasks.of(node) for name, node in analysed.items()}
            bodies = {name: self._body(node) for name, node in analysed.items()}
        checker, diagnostics = loader.check(program)
        if diagnostics:
            first = diagnostics[0]
            raise Fault(first.code, first.message, first.token, first.hint)
        facts = ModuleFacts(checker, tasks, bodies, tests=unit is not None and number == 0)
        self._infer(facts, analysed)
        self.warnings = checker.warnings
        # Who calls what, for the rules of [permissions]: they are about the whole program.
        self.calls = module_calls(facts.hosts, _BUNDLED_FOLDERS) if unit is not None and unit.store.permissions is not None else {}
        # What this module made from generics, by what it is made of: a program has a limit on them.
        made = StableNames(self.names.modules, facts.ir.made_names)
        self.copies = {"functions": {made.text(copy) for copy in facts.ir.copies},
                       "data": {made.text(name) for name in facts.ir.made_names if name.startswith("@data_")},
                       "closures": dict(getattr(checker, "closure_spec_counts", {}))}

    def _stable(self, name):
        return self.names.text(name).removeprefix("::")

    def _body(self, node):
        self.placed.clear()
        return [self.data(statement) for statement in node.children]

    def _infer(self, facts, analysed):
        """Add the inferred facts of every item."""
        types = {name for name, node in self.nodes.items() if node.kind in {"type", "enum"} and not node.attrs.get("type_params")}
        done, pending = set(), [name for name in self.nodes if self._stable(name) in self.items]
        while pending:
            name = pending.pop()
            if name in done: continue
            done.add(name)
            if self._stable(name) not in self.items: self._add(name, "private")
            item = self.items[self._stable(name)]
            if name in types:
                item[DECLARED]["facts"], item[EFFECTS] = map(self.data, facts.of_type(self._stored(Ty(name))))
            elif name in analysed:
                found = facts.of_function(name)
                # Bodies are plain data already.
                item.update({group: self.data(held) if group != EMIT else held for group, held in found.items()})
                if self.forms is None: pending += self._mentioned(item[EMIT])
                elif name in facts.ir.functions: self.imported[name] = facts.imported(name)
        self.items = dict(sorted(self.items.items()))

    def _stored(self, ty):
        """The type that a value of ty has after the check: a distinct type is its base there."""
        while ty.name in self.bases: ty = self.bases[ty.name]
        return ty

    def _add(self, name, access):
        node = self.nodes[name]
        if self.forms is not None: self.forms[name] = self._form(node)
        self.placed.clear()
        item = self.items[self._stable(name)] = {DECLARED: {"access": access, **self.data(node if compiled_by_importers(node) else without_body(node))}}
        return self._mentioned(item)

    def _form(self, node):
        """The declaration as importers get it: what data() leaves out is gone, but for positions and the
        spelling of fields, which only messages show."""
        form = clone_ast(node if compiled_by_importers(node) else without_body(node))
        # without_body shares the attributes, but a clone has its own.
        for key in ("declaration_id", "export", "export_core"): form.attrs.pop(key, None)
        return form

    def _declare(self):
        exported = {symbol for symbol in self.public.values() if symbol in self.nodes}
        # An implementation is usable wherever its trait and type are, with no name of its own.
        implementations = {name for name, node in self.nodes.items() if "trait_impl" in node.attrs}
        traits = {name for name, node in self.nodes.items()
                  if "trait_dispatch" in node.attrs and node.attrs["trait_dispatch"][0] in self.public.values()}
        pending = sorted(exported | implementations | traits)
        values = {name: {"constant": value} for name, value in self.constants.items() if name in self.public}
        values |= {name: {"alias": target} for name, target in self.aliases.items() if name in self.public}
        for name, value in values.items():
            self.placed.clear()
            self.items[name] = {DECLARED: {"access": self._access(name), **self.data(value)}}
            pending += self._mentioned(self.items[name])
        public_names = {symbol: name for name, symbol in self.public.items()}
        while pending:
            name = pending.pop()
            if self._stable(name) in self.items: continue
            access = self._access(public_names[name]) if name in exported else "pub" if name in implementations | traits else "private"
            pending += self._add(name, access)

    def _access(self, name):
        return "package" if name in self.package_only else "pub"

    def _mentioned(self, data):
        """The declarations of this module whose names occur in data."""
        words = set(_WORD.findall(json.dumps(data)))
        return [name for name in self.nodes if self._stable(name) in words]

    def data(self, value):
        """value as plain data, with stable names in place of numbered ones."""
        if isinstance(value, Node):
            attrs = {key: held if key == "message" else self.data(held) for key, held in sorted(value.attrs.items()) if key not in _LEFT_OUT and held is not None}
            # The text of a literal is not a name.
            result = {"kind": value.kind, "value": value.value if value.kind == "literal" and type(value.value) is str else self.data(value.value)}
            if attrs: result["attrs"] = attrs
            if value.children: result["children"] = [self.data(child) for child in value.children]
            return result
        if isinstance(value, Ty): return {"type": self.names.text(written(value))}
        if isinstance(value, Affine): return {"size": self.names.text(str(value))}
        if isinstance(value, str):
            placed = _PLACED.fullmatch(value)
            return f"{placed[1]}{self.placed.setdefault(value, len(self.placed))}" if placed else self.names.text(value)
        if value is None or isinstance(value, (bool, int)): return value
        if isinstance(value, float): return {"float": value.hex()}
        if isinstance(value, bytes): return {"bytes": value.hex()}
        if isinstance(value, (list, tuple)): return [self.data(held) for held in value]
        if isinstance(value, (set, frozenset)): return sorted((self.data(held) for held in value), key=encoded)
        if isinstance(value, dict) and any(isinstance(held, Node) for held in value.values()):
            # The fields of a record are computed in the order of the source.
            return [[self.data(key), self.data(held)] for key, held in value.items()]
        if isinstance(value, dict): return {self.names.text(str(key)): self.data(held) for key, held in value.items()}
        if isinstance(value, Token): return None  # a position
        if isinstance(value, StaticTable):
            if value.key is None: return {"table": self.data(value.ty), "values": self.data(value.values)}
            # Its values are known only after the check; its hidden function has the initialiser.
            file, name = value.key.rsplit(":", 1)
            return {"constant": self.names.text(f"m{self.files.index(file)}__{name}@const")}
        raise TypeError(f"No interface form for {type(value).__name__}")

    def document(self, declared=False):
        """The canonical form. Each group of facts of an item has its own hash, so an importer depends only on those it asks for.
        declared leaves out what the compiler infers."""
        groups = (DECLARED,) if declared else GROUPS
        items = {name: {group: item[group] for group in groups if group in item} for name, item in self.items.items()}
        items = {name: {"hash": {group: digest(held) for group, held in item.items()}, **item} for name, item in items.items()}
        return {"format": FORMAT, "module": self.module, "hash": digest(items), "items": items}


def written(ty):
    """A type as text. str() leaves out a size that no type of the language has today."""
    sized = {"array", "buffer", "error", "fn"}
    plain = ty.name in sized or ty.size in (None, "id", "task.Cancel", "time.Clock")
    return str(ty) if plain else repr(ty)


def compiled_by_importers(node):
    """Whether a call from another module makes a copy of the function, so that its body is needed there."""
    if node.kind != "fn" or "constant" in node.attrs or node.attrs.get("mut_return"): return True
    return any(p.attrs["comptime"] or p.attrs["type"].name == "fn" and p.attrs["type"].size != "own"
               for p in node.attrs["params"]) or bool(node.attrs.get("trait_default") or node.attrs.get("trait_generic"))


def without_body(node):
    return Node(node.kind, node.token, node.value, [], node.attrs)


def encoded(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def digest(data):
    return sha256(encoded(data).encode()).hexdigest()
