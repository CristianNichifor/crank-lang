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

DeclarationEnvironments answers the other query of a request: which modules'
declarations a function's carried per-function checks may have read.
"""
from dataclasses import dataclass
import re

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
    """The seeds and every node that reaches one."""
    if not seeds:
        return set()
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


def _rebuild_closures(edges, build, selected):
    """Limit the bitsets to functions reached by the summaries being rebuilt."""
    if not build:
        return {}
    if len(build) == len(selected) and len(build) > 1:
        return _transitive_closures(edges, build)

    reached = {name: edges[name] for name in build}
    pending = list(build)
    while pending:
        for target in edges[pending.pop()]:
            if target not in reached:
                reached[target] = edges[target]
                pending.append(target)
    if len(build) == 1:
        # A single summary needs no per-component bitsets, even for a cycle.
        root, = build
        del reached[root]
        return {root: sorted(reached)}
    return _transitive_closures(reached, build)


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
    closures = _rebuild_closures(edges, build, selected)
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


# Declarations that act on functions which never import them: an impl decides
# dispatch, destruction and must-consume for its type everywhere, and foreign or
# unsafe features are properties of the program. The word alone counts, also in
# a comment or string, which only causes conservative misses.
_AMBIENT_WORDS = re.compile(r'\b(?:impl|trait|extern|unsafe|NativeAllocator|native_allocator)\b')


class DeclarationEnvironments:
    """The declarations each module's functions can depend on, for one request.

    revision is the program's interface revision: one (module, digest) row per
    module in load order, each covering all its source except the bodies of
    concrete functions. A function sees its own module, the modules that one
    imports, directly or not, and the ambient modules with all they import.
    Ambient are bundled modules, modules no import names (the prelude, the
    error enums of builtins) and modules with one of _AMBIENT_WORDS.

    Rows keep the load position, which numbers the declarations of a module,
    and the files its imports resolved to. Environments are only worked out for
    a request whose revision differs from the retained one.
    """
    __slots__ = ('revision', '_rows', '_positions', '_edges', '_ambient', '_known')

    def __init__(self, revision, imports, sources, entry, *, bundled):
        self.revision = revision
        self._positions = {name: index for index, (name, _) in enumerate(revision)}
        edges = {name: set() for name in self._positions}
        for importer, target in imports:
            edges[importer].add(target)
        self._edges = edges
        self._rows = tuple((index, name, digest, tuple(sorted(edges[name])))
                           for index, (name, digest) in enumerate(revision))
        named = self._reached({entry})
        self._ambient = self._reached({
            name for name in edges
            if name not in named or name in bundled or _AMBIENT_WORDS.search(sources[name])})
        self._known = {}

    def _reached(self, roots):
        found, pending = set(roots), list(roots)
        while pending:
            for target in self._edges[pending.pop()]:
                if target not in found:
                    found.add(target)
                    pending.append(target)
        return found

    def _module(self, key):
        """The module of an ordinary declaration, or None for a program-wide check."""
        (source_id, _), name = key[0], key[1]
        module, _, _, declared = source_id
        position = self._positions.get(module)
        if position is None or name not in (declared, f'm{position}__{declared}'):
            # A copy the compiler made of a declaration, or an impl method: its
            # body can name declarations of the module that asked for it.
            return None
        return module

    def of(self, key):
        """Everything outside the body of the function with this reuse key that its checks can read."""
        module = self._module(key)
        if module is None:
            return self._rows
        known = self._known.get(module)
        if known is None:
            known = self._known[module] = tuple(self._rows[index] for index in sorted(
                self._positions[name] for name in self._ambient | self._reached({module})))
        return known

    def carried(self, retained):
        """The retained keys whose environment is unchanged; retained is (environments, keys) or None."""
        if retained is None:
            return frozenset()
        previous, keys = retained
        if previous.revision == self.revision and previous._rows == self._rows:
            return keys
        if not keys or previous._positions != self._positions or previous._ambient != self._ambient:
            return frozenset(key for key in keys if previous.of(key) == self.of(key))

        # With stable positions and ambient membership, a module sees a difference
        # exactly when it reaches a changed row or an ambient row changed. Import
        # targets are part of the row, so the first changed edge on an old path
        # is itself visible on the new path. One reverse walk serves all keys.
        changed = {row[1] for before, row in zip(previous._rows, self._rows, strict=True)
                   if before != row}
        if not changed.isdisjoint(self._ambient):
            return frozenset()
        dirty = _reaching(self._edges, changed)
        return frozenset(key for key in keys
                         if (module := self._module(key)) is not None and module not in dirty)
