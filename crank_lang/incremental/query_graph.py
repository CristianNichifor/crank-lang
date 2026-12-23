"""Demand-driven checked dependencies retained between requests of one session.

A request asks for the summaries of its replayable functions. Only those and
the functions they reach are walked: no other function can contribute to such
a summary, apart from sharing an instance identity, which is checked over the
whole program. Every summary equals the one checked_function_dependencies()
extracts from the same IR.

One node per demanded function retains its local facts: metadata, calls, layouts
and checked facts. They are extracted from the analyzed IR in every request and
compared with the retained ones, so neither a source revision nor a replayed
body vouches for them. A function whose facts differ is dirty, and so is every
function that reaches one. The rest keep the records and summary they had, and
comparing those with a retained entry no longer repeats the facts of each
callee for each caller.

Extraction itself is not skipped. A digest of the analyzed function would make
that safe, but computing one took longer than extracting the facts again.

A graph holds immutable facts only, never an IR, checker or session. It is
staged with the function entries of its request and published or dropped with
them. It has no serialized form.
"""
from dataclasses import dataclass

from crank_lang.incremental.checked_dependencies import (
    ExternalCallDependency, FunctionDependencyRef, FunctionDependencySummary,
    _BUILTIN_TYPES, _binding_index, _checked_facts, _checked_function_dependencies,
    _function_calls, _layout_dependencies, _propagate_incomplete_dependencies,
    _record_layouts, _source_metadata, _transitive_closures, _walk_function)


@dataclass(frozen=True, slots=True)
class QueryGraphStats:
    """What one request did. The counts depend on its IR and the previous graph only."""
    functions: int = 0           # in the program
    demanded: int = 0            # selected functions and all they reach
    unchanged: int = 0           # demanded, local facts equal to the retained ones
    changed: int = 0             # demanded, new or with different facts
    dirty: int = 0               # changed, incomplete, or reaching such a function
    dropped: int = 0             # retained before, not retained now
    summaries_reused: int = 0
    summaries_built: int = 0


@dataclass(frozen=True, slots=True)
class _QueryNode:
    local: tuple                 # metadata, calls, layouts, checked facts
    bindings: tuple              # the StableBindingRef objects those facts share
    ref: FunctionDependencyRef
    summary: FunctionDependencySummary | None


@dataclass(frozen=True, slots=True)
class QueryGraph:
    nodes: dict
    stats: QueryGraphStats


def _instance_owners(ir):
    owners = {}
    for name, function in ir.functions.items():
        instance = function.attrs.get('function_instance_id')
        try:
            owners.setdefault(instance, []).append(name)
        except TypeError:
            pass  # Not hashable, so not valid metadata either.
    return owners


def _reaching(edges, seeds):
    """The seeds and every function that reaches one."""
    callers = {}
    for name, targets in edges.items():
        for target in targets:
            callers.setdefault(target, []).append(name)
    dirty, pending = set(seeds), list(seeds)
    while pending:
        for caller in callers.get(pending.pop(), ()):
            if caller not in dirty:
                dirty.add(caller)
                pending.append(caller)
    return dirty


def query_function_dependencies(ir, *, select, previous=None):
    """Return the selected summaries of ir and the graph that describes them."""
    if getattr(ir, 'source_native_only_token', None) is not None or ir.native_providers:
        # Every summary needs the whole program, so none is worth retaining.
        summaries = _checked_function_dependencies(ir, select=select)
        return summaries, QueryGraph({}, QueryGraphStats(
            functions=len(ir.functions), demanded=len(ir.functions),
            changed=len(ir.functions), dirty=len(ir.functions),
            dropped=len(previous.nodes) if previous is not None else 0,
            summaries_built=len(summaries)))
    retained = previous.nodes if previous is not None else {}
    selected = [name for name, function in ir.functions.items() if select(name, function)]
    binding_ids, bindings_by_instance = _binding_index(ir) if selected else ({}, {})
    local, bindings_of, fallbacks, changed = {}, {}, {}, set()
    record_layouts, record_edges, types = None, {}, {}

    pending = list(reversed(selected))
    while pending:
        name = pending.pop()
        if name in local:
            continue
        function = ir.functions[name]
        fallback = fallbacks[name] = set()
        info = _source_metadata(function, require_instance=True)
        if info is None:
            fallback.add('function lacks stable source/instance metadata')
        if function.attrs.get('using') is not None:
            fallback.add('ambient context dependency')
        bindings = bindings_by_instance.get(info[1], ()) if info is not None else ()
        node = retained.get(name)
        if node is not None:
            # Equal references become one object, so equal facts compare by identity.
            known = {ref: ref for ref in node.bindings}
            for identity, _ in bindings:
                ref = binding_ids[identity]
                binding_ids[identity] = known.get(ref, ref)
        walked, type_names = _walk_function(function)
        calls = _function_calls(walked, ir, fallback)
        if (type_names <= _BUILTIN_TYPES and type_names.isdisjoint(ir.records)
                and type_names.isdisjoint(ir.contexts)):
            layouts = ()
        else:
            if record_layouts is None:
                record_layouts = _record_layouts(ir)
            layouts = _layout_dependencies(ir, type_names, record_layouts, fallback, record_edges)
        facts = _checked_facts(function, walked, binding_ids, bindings, fallback, types)
        local[name] = (info, calls, layouts, facts)
        bindings_of[name] = tuple(binding_ids[identity] for identity, _ in bindings)
        if node is not None and node.local == local[name]:
            local[name] = node.local
        else:
            changed.add(name)
        for kind, target in calls:
            if kind == 'function' and target not in ir.foreign_functions and target not in local:
                pending.append(target)

    if local:
        owners = _instance_owners(ir)
        for name, (info, _, _, _) in local.items():
            if info is not None and len(owners[info[1]]) > 1 and sum(
                    _source_metadata(ir.functions[owner], require_instance=True) is not None
                    for owner in owners[info[1]]) > 1:
                fallbacks[name].add('duplicate function instance identity')

    refs = {}
    for name, (info, _, layouts, facts) in local.items():
        if name not in changed:
            refs[name] = retained[name].ref
        elif info is not None:
            _, instance, signature, body, _, generic = info
            refs[name] = FunctionDependencyRef(instance, signature, body, generic, layouts, facts)

    direct_refs, edges, foreign_callers = {}, {}, set()
    for name, (_, calls, _, _) in local.items():
        direct, resolved = [], []
        for kind, target in calls:
            if kind == 'builtin':
                direct.append(ExternalCallDependency(kind, target))
            elif target in ir.foreign_functions:
                # A foreign declaration has no node that could become dirty, so
                # a summary that names one is never retained.
                foreign_callers.add(name)
                info = _source_metadata(ir.foreign_functions[target])
                if info is None:
                    fallbacks[name].add('foreign callee lacks stable source metadata')
                    continue
                source_id, instance, signature, body, _, generic = info
                direct.append(FunctionDependencyRef(
                    instance if instance is not None else (source_id, ()),
                    signature, body, generic, (), ()))
            elif target not in refs:
                fallbacks[name].add('callee lacks stable function identity')
            else:
                direct.append(refs[target])
                resolved.append(target)
        direct_refs[name], edges[name] = tuple(direct), tuple(resolved)

    _propagate_incomplete_dependencies(edges, fallbacks)
    dirty = _reaching(edges, changed.union(name for name, reasons in fallbacks.items() if reasons))

    summaries, build = {}, []
    for name in selected:
        summaries[name] = (retained[name].summary
                           if name not in dirty and name not in foreign_callers else None)
        if summaries[name] is None:
            build.append(name)
    closures = _transitive_closures(edges, build)
    for name in build:
        info, _, layouts, facts = local[name]
        source_id, instance, signature, body, location, generic = info or (None,) * 6
        reasons = fallbacks[name]
        summaries[name] = FunctionDependencySummary(
            name, source_id, instance, signature, body, location, direct_refs[name],
            tuple(refs[target] for target in closures[name]), layouts, generic, facts,
            bool(reasons), tuple(sorted(reasons)))

    # An incomplete function is dirty in every request, so nothing of it is kept.
    nodes = {name: _QueryNode(facts, bindings_of[name], refs[name],
                              summaries.get(name) if name not in foreign_callers else None)
             for name, facts in local.items() if not fallbacks[name]}
    return summaries, QueryGraph(nodes, QueryGraphStats(
        functions=len(ir.functions), demanded=len(local),
        unchanged=len(local) - len(changed), changed=len(changed), dirty=len(dirty),
        dropped=sum(name not in nodes for name in retained),
        summaries_reused=len(selected) - len(build), summaries_built=len(build)))
