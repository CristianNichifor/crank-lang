"""What the compiler infers from the bodies of one module, for its importers.

docs/design/module-interfaces-design.md, sections 3 and 4. A fact is about one
function or one type, and names a parameter by its position. UNKNOWN stands in
place of the facts of a function whose body is in C, and of one that meets an
own fn value: which closures that can be follows from the whole program.
"""
from dataclasses import dataclass

from crank_lang.frontend.error_data import carries_data
from crank_lang.frontend.frontend import TYPES, Ty
from crank_lang.frontend.key_policies import allowed_calls
from crank_lang.semantics.arena_provenance import ArenaProvenance, describe, walk
from crank_lang.semantics.drop_calls import DropCalls, why_on_caller
from crank_lang.semantics.function_effects import _FLAGS, compute_function_effects
from crank_lang.semantics.host_uses import HostUses
from crank_lang.semantics.origins import STATIC
from crank_lang.semantics.ownership import must_consume_predicate, owns

UNKNOWN = "unknown"
BORROW, EFFECTS, TASK, EMIT = "borrow", "effects", "task", "emit"
_CLOSURE = "ClosureFn_"  # an own fn type after the check (closures_escaping.py)
_LAYOUTS = ("native64", "wasm32")


@dataclass(frozen=True)
class ImportedFunction:
    """The facts of one function in the form that the passes of the check read (incremental/module_unit.py)."""
    origins: tuple | None  # origins.py: where a returned view may come from
    memory: object      # arena_provenance.py: its Summary
    slabs: dict         # Brands: requirements
    ids: frozenset      # Brands: results
    clears: frozenset   # Brands
    host: tuple         # host_uses.py: the uses it answers for, under a table of permissions
    key_policy: bool    # key_policies.py: whether a key policy may call it
    projections: tuple = ()  # immutable returned slice transfers for descriptor replay
    apart: tuple = ()   # task_loans.py: pairs of parameters that must show different host tokens
    starts_program: bool = False  # drop_calls.py: whether it can reach the start of another program


def allocator_facts(summary):
    """Effects propagated by arena provenance through a call, including calls inside a copy."""
    return {"allocates_from": describe({(): summary.allocates_from})[0]["roots"],
            "constructs": sorted(summary.constructs), "unknown_foreign": summary.unknown_foreign}


def borrow_facts(origins, summary, slabs, ids, clears, projections=(), apart=()):
    """What a caller must know about memory that the function returns, stores, releases or clears, as plain data."""
    atoms = lambda held: describe({(): held})[0]["roots"]
    return {
        # Where a returned view may come from; None for a result without a view.
        **({"projections": projections} if projections else {}),
        **({"tokens_apart": apart} if apart else {}),
        "view_of": None if origins is None else [{STATIC: "static", -1: UNKNOWN}.get(origin, origin) for origin in origins],
        "result": describe(summary.returned), "result_backing": atoms(summary.return_backing),
        "stores": [{"parameter": index, "path": path, "from": describe(held)} for (index, path), held in sorted(summary.stores.items())],
        "borrow_stores": [{"parameter": index, "from": atoms(held)} for index, held in sorted(summary.borrow_stores.items())],
        "releases": atoms(summary.releases), "deferred": atoms(summary.deferred), "restricted": atoms(summary.restricted),
        "ids": {"slab_of": [{"parameter": index, "slab": slab, "path": path}
                            for index, (slab, path) in sorted(slabs.items())],
                "result": [{"kind": kind, "parameter": index, "path": path[0] if path else ()}
                           for kind, index, *path in sorted(ids)],
                "clears": [{"parameter": index, "path": path} for index, path in sorted(clears)]},
    }


def calls_growth(ir, fn, called=None):
    # called: the names fn's call nodes name, when the caller already walked fn.
    if called is None: called = {ir.call_parts(n)[0] for n in walk(fn) if n.kind == "call"}
    if "buffer.grow" in called: return True
    # An insert whose push grows by itself is still that slow path when it
    # may also rebuild an index (core.map append, core.key_map append).
    return bool(called & {"buffer.push", "buffer.append"}) and any(
        n.kind == "call" and ir.call_parts(n)[0] == "buffer.grow"
        for name in called if name in ir.functions for n in walk(ir.functions[name]))


class TaskFacts:
    """Read from the program before its check, as the pass that places the tasks reads it."""

    def __init__(self, program):
        from crank_lang.frontend.task_forms import _Rewriter
        self._tasks = _Rewriter(program)

    def of(self, function):
        from crank_lang.frontend.task_forms import TASK_SUBMIT_COST
        return {"cost": min(self._tasks.static_cost(function), TASK_SUBMIT_COST)}


class ModuleFacts:
    """The facts of one checked module. bodies: the parsed body of each function, as plain data."""

    def __init__(self, checker, tasks, bodies):
        from crank_lang.ir.ir import lower
        self.tasks, self.bodies = tasks, bodies
        checker.include_tests = False
        self.ir = lower(checker, _observe=self._analyse)
        self.must_consume = must_consume_predicate(checker, self.ir.records)
        self.effects = compute_function_effects(self.ir, origins=False)
        self.hosts, self.drops = HostUses(self.ir), DropCalls(self.ir)
        self._closures = {}

    def _analyse(self, ir, provenance, brands):
        self.provenance, self.brands = provenance, brands
        if provenance is None:
            # The check does not run this pass for a program without allocators.
            # It reads the program before the drops of last uses are in it.
            self.provenance = ArenaProvenance(ir)
            self.provenance.run()

    def of_function(self, name):
        """fact group -> facts."""
        if name not in self.ir.functions or any(map(self._meets_closure, self.hosts.reachable([name]))):
            return dict.fromkeys((BORROW, EFFECTS, TASK, EMIT), UNKNOWN)
        return {BORROW: self._borrow(name), EFFECTS: self._function_effects(name), TASK: self._task(name), EMIT: self._emit(name)}

    def _meets_closure(self, name):
        if name not in self._closures:
            function = self.ir.functions[name]
            nodes = [*function.attrs["params"], *walk(function)]
            types = {ty for node in nodes for key in ("type", "resolved", "return") if type(ty := node.attrs.get(key)) is Ty}
            self._closures[name] = any("function" in self._holds(ty) for ty in types)
        return self._closures[name]

    def _holds(self, ty):
        """Which of view, reference, id and function a value of ty holds at any depth."""
        records = self.ir.records
        held, seen, pending = set(), set(), [ty]
        while pending:
            part = pending.pop()
            if part.size == "id": held.add("id"); continue
            if part.name == "slice": held.add("view")
            if part.name == "ref" and part is not ty: held.add("reference")
            if part.name.startswith(_CLOSURE): held.add("function"); continue
            pending.extend(item for item in (part.elem, *part.args) if item is not None)
            if part.name in records and part.name not in seen:
                seen.add(part.name)
                pending.extend(field.attrs["type"] for field in records[part.name].children)
        return held

    def _borrow(self, name):
        from crank_lang.ir.descriptor_results import projection_summary
        origins = self.ir.functions[name].attrs.get("return_origins")
        return borrow_facts(origins, self.provenance.summaries[name],
                            self.brands.requirements[name], self.brands.results[name], self.brands.clears[name],
                            projection_summary(self.ir, name) if origins else (), self.ir.tokens_apart.get(name, ()))

    def _function_effects(self, name):
        summary = self.provenance.summaries[name]
        return {**self._observable([name]), "key_policy": bool(allowed_calls(self.ir, [name])),
                **allocator_facts(summary)}

    def _observable(self, names):
        """What running these functions may do. The reasons name private functions, so they are left out."""
        uses = set(self.hosts.charged(names))
        every = {use for name in self.hosts.reachable(names) for use in self.hosts.direct(name)[0]}
        return {"may": [flag.removeprefix("may_") for flag in _FLAGS if any(self.effects[name][flag] for name in names)],
                "host": sorted(uses), "host_through_arguments": sorted(every - uses)}

    def _task(self, name):
        return {"safe": why_on_caller((name,), self.drops, {}) is None, **self.tasks[name]}

    def _emit(self, name):
        from crank_lang.ir.loop_accumulators import is_comparison
        function = self.ir.functions[name]
        calls_none = not self.drops.of_function(function) and not any(
            node.kind == "function_ref" or node.kind == "call" and (node.attrs.get("indirect") or self.ir.call_parts(node)[0] in self.ir.functions)
            for node in walk(function))
        # The C units of importers hold a copy of a leaf of core:, whose text follows from its body.
        return {"grows_storage": calls_growth(self.ir, function),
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
        if carries_data(records, ty):
            # An include does not show in the source that it brings data.
            included = [f"{v.value} {{ {v.attrs['named_fields']} }}" for v in records[ty.name].children
                        if "origin" in v.attrs and "named_fields" in v.attrs]
            if included: facts["included_data"] = included
        return facts, UNKNOWN if "function" in held else self._observable(sorted(self.drops.of_type(ty)))
