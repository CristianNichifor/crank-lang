"""What the compiler infers from the bodies of one module, for its importers.

docs/design/module-interfaces-design.md, sections 3 and 4. A fact is about one
function or one type, and names a parameter by its position. UNKNOWN stands in
place of the facts of a function whose body is in C, and of one that meets an
own fn value: which closures that can be follows from the whole program.
"""
from dataclasses import dataclass

from crank_lang.frontend.frontend import TYPES, Fault, Ty
from crank_lang.semantics.arena_provenance import ArenaProvenance, describe, walk
from crank_lang.semantics.drop_calls import DropCalls, pool_safe
from crank_lang.semantics.function_effects import _FLAGS, compute_function_effects
from crank_lang.semantics.host_uses import HostUses
from crank_lang.semantics.origins import STATIC, Brands
from crank_lang.semantics.ownership import must_consume_predicate, owns

UNKNOWN = "unknown"
BORROW, EFFECTS, TASK, EMIT = "borrow", "effects", "task", "emit"
_CLOSURE = "ClosureFn_"  # an own fn type after the check (closures_escaping.py)
_LAYOUTS = ("native64", "wasm32")


@dataclass(frozen=True)
class ImportedFunction:
    """The facts of one function in the form that the passes read. The interface holds the same as plain data."""
    origins: tuple      # origins.py: where a returned view may come from
    memory: object      # arena_provenance.py: its Summary
    slabs: dict         # Brands: requirements
    ids: frozenset      # Brands: results
    clears: frozenset   # Brands
    effects: tuple      # function_effects.py: the flags that are set
    host: tuple         # host_uses.py: the uses it answers for
    key_policy: bool    # key_policies.py: whether a key policy may call it


class TaskFacts:
    """Read from the program before its check, as the pass that places the tasks reads it."""

    def __init__(self, program):
        from crank_lang.frontend.task_forms import _Rewriter
        self._tasks = _Rewriter(program)

    def of(self, function):
        from crank_lang.frontend.task_forms import TASK_SUBMIT_COST
        return {"safe": self._tasks.task_safe(function, set()),
                "cost": min(self._tasks.static_cost(function), TASK_SUBMIT_COST)}


class ModuleFacts:
    """The facts of one checked module. bodies: the parsed body of each function, as plain data.

    tasks and bodies are None in the check of one module: the cost of a callee and C code are not known there."""

    def __init__(self, checker, tasks, bodies, tests=False):
        from crank_lang.ir.ir import lower
        self.tasks, self.bodies = tasks, bodies
        checker.include_tests = tests
        self.ir = lower(checker, _observe=self._analyse)
        self.must_consume = must_consume_predicate(checker, self.ir.records)
        self.effects = compute_function_effects(self.ir)
        self.hosts, self.drops = HostUses(self.ir), DropCalls(self.ir)
        self._closures = {}

    def _analyse(self, ir):
        # These passes keep no result, or do not run for a program without allocators or ids.
        # They read the program before the drops of last uses are in it.
        self.provenance, self.brands = ArenaProvenance(ir), Brands(ir)
        self.provenance.run()
        self.brands.run()

    def of_function(self, name):
        """fact group -> facts."""
        if name not in self.ir.functions or any(map(self._meets_closure, self.hosts.reachable([name]))):
            return dict.fromkeys((BORROW, EFFECTS, TASK, EMIT), UNKNOWN)
        return {BORROW: self._borrow(name), EFFECTS: self._function_effects(name), TASK: self._task(name), EMIT: self._emit(name)}

    def imported(self, name):
        """The facts of a function for the check of an importer."""
        function, flags = self.ir.functions[name], self.effects[name]
        return ImportedFunction(tuple(function.attrs.get("return_origins", ())), self.provenance.summaries[name],
                                self.brands.requirements[name], frozenset(self.brands.results[name]), frozenset(self.brands.clears[name]),
                                tuple(flag for flag in _FLAGS if flags[flag]), tuple(self.hosts.charged([name])), self._key_policy(name))

    def _key_policy(self, name):
        from crank_lang.frontend.key_policies import check_calls
        try: check_calls(self.ir, [name])
        except Fault: return False
        return True

    def _meets_closure(self, name):
        if name not in self._closures:
            function = self.ir.functions[name]
            nodes = [*function.attrs["params"], *walk(function)]
            types = {ty for node in nodes for key in ("type", "resolved", "return") if type(ty := node.attrs.get(key)) is Ty}
            self._closures[name] = any("function" in self._holds(ty) for ty in types)
        return self._closures[name]

    def _holds(self, ty):
        """Which of view, id and function a value of ty holds at any depth."""
        records = self.ir.records
        held, seen, pending = set(), set(), [ty]
        while pending:
            part = pending.pop()
            if part.size == "id": held.add("id"); continue
            if part.name == "slice": held.add("view")
            if part.name.startswith(_CLOSURE): held.add("function"); continue
            pending.extend(item for item in (part.elem, *part.args) if item is not None)
            if part.name in records and part.name not in seen:
                seen.add(part.name)
                pending.extend(field.attrs["type"] for field in records[part.name].children)
        return held

    def _borrow(self, name):
        summary, function = self.provenance.summaries[name], self.ir.functions[name]
        origins = function.attrs.get("return_origins")
        atoms = lambda held: describe({(): held})[0]["roots"]
        return {
            # Where a returned view may come from; None for a result without a view.
            "view_of": None if origins is None else [{STATIC: "static", -1: UNKNOWN}.get(origin, origin) for origin in origins],
            "result": describe(summary.returned), "result_backing": atoms(summary.return_backing),
            "stores": [{"parameter": index, "path": path, "from": describe(held)} for (index, path), held in sorted(summary.stores.items())],
            "borrow_stores": [{"parameter": index, "from": atoms(held)} for index, held in sorted(summary.borrow_stores.items())],
            "releases": atoms(summary.releases), "deferred": atoms(summary.deferred), "restricted": atoms(summary.restricted),
            "ids": {"slab_of": [{"parameter": index, "slab": slab, "path": path}
                                for index, (slab, path) in sorted(self.brands.requirements[name].items())],
                    "result": [{"kind": kind, "parameter": index, "path": path[0] if path else ()}
                               for kind, index, *path in sorted(self.brands.results[name])],
                    "clears": [{"parameter": index, "path": path} for index, path in sorted(self.brands.clears[name])]},
        }

    def _function_effects(self, name):
        summary = self.provenance.summaries[name]
        return {**self._observable([name]), "key_policy": self._key_policy(name),
                "allocates_from": describe({(): summary.allocates_from})[0]["roots"],
                "constructs": sorted(summary.constructs), "unknown_foreign": summary.unknown_foreign}

    def _observable(self, names):
        """What running these functions may do. The reasons name private functions, so they are left out."""
        uses = set(self.hosts.charged(names))
        every = {use for name in self.hosts.reachable(names) for use in self.hosts.direct(name)[0]}
        return {"may": [flag.removeprefix("may_") for flag in _FLAGS if any(self.effects[name][flag] for name in names)],
                "host": sorted(uses), "host_through_arguments": sorted(every - uses)}

    def _task(self, name):
        if self.tasks is None: return UNKNOWN
        facts = self.tasks[name]
        return {**facts, "safe": facts["safe"] and pool_safe((name,), self.drops, {})}

    def _emit(self, name):
        if self.bodies is None: return UNKNOWN
        from crank_lang.backends.c.backend import CBackend
        from crank_lang.ir.loop_accumulators import is_comparison
        function = self.ir.functions[name]
        calls_none = not self.drops.of_function(function) and not any(
            node.kind == "function_ref" or node.kind == "call" and (node.attrs.get("indirect") or self.ir.call_parts(node)[0] in self.ir.functions)
            for node in walk(function))
        # The C units of importers hold a copy of a leaf of core:, whose text follows from its body.
        return {"grows_storage": CBackend.calls_growth(self.ir, function),
                "comparison": self.bodies[name] if is_comparison(function) else None,
                "inline": self.bodies[name] if calls_none and function.attrs.get("core_module") else None}

    def of_type(self, ty):
        """(facts that follow from the fields, what destroying a value may do)."""
        from crank_lang.backends.shared.backend_layouts import BackendLayouts
        records = self.ir.records
        if ty.elem is None and ty.name not in records and ty.name not in TYPES: return UNKNOWN, UNKNOWN
        layouts, held, sizes = BackendLayouts(records), self._holds(ty), {}
        for target in _LAYOUTS:
            layout = layouts.layout(ty, target)
            sizes[target] = [layout.size, layout.alignment]
        facts = {"owns": owns(ty, records), "must_consume": self.must_consume is not None and self.must_consume(ty),
                 "holds": sorted(held), "size_and_alignment": sizes}
        return facts, UNKNOWN if "function" in held else self._observable(sorted(self.drops.of_type(ty)))
