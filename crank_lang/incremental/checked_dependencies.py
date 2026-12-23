"""Frozen structural dependencies of fully checked concrete functions.

These records describe checked IR, not syntax-only authorization. Every source
identity is producer-stamped; missing or ambiguous identity data fails closed.
"""
from dataclasses import dataclass

from crank_lang.semantics.affine import Affine
from crank_lang.frontend.frontend import Node, NUMBERS, NUMERIC_INTRINSICS, RESERVED_DECLARATIONS, TYPES, Ty, VOID


@dataclass(frozen=True, slots=True)
class StableBindingRef:
    function_instance_id: tuple
    local_ordinal: int


@dataclass(frozen=True, slots=True)
class GenericSourceDependency:
    source_declaration_id: tuple
    source_signature_sha256: str
    source_body_sha256: str


@dataclass(frozen=True, slots=True)
class RecordLayoutDependency:
    instance_id: tuple
    source_declaration_id: tuple
    source_signature_sha256: str
    source_body_sha256: str
    fields: tuple


@dataclass(frozen=True, slots=True)
class FunctionDependencyRef:
    function_instance_id: tuple
    source_signature_sha256: str
    source_body_sha256: str
    generic_source: GenericSourceDependency | None
    record_layouts: tuple[RecordLayoutDependency, ...]
    checked_facts: tuple


@dataclass(frozen=True, slots=True)
class ExternalCallDependency:
    kind: str
    name: str


@dataclass(frozen=True, slots=True)
class FunctionDependencySummary:
    name: str
    source_declaration_id: tuple | None
    function_instance_id: tuple | None
    source_signature_sha256: str | None
    source_body_sha256: str | None
    source_location_sha256: str | None
    direct_callees: tuple
    transitive_callees: tuple[FunctionDependencyRef, ...]
    record_layouts: tuple[RecordLayoutDependency, ...]
    generic_source: GenericSourceDependency | None
    checked_facts: tuple
    whole_program_fallback: bool
    fallback_reasons: tuple[str, ...]


_CHECKED_FUNCTION_ATTRS = (
    'owner_effects', 'allocator_effects', 'arena_return_params', 'return_origins',
    'using', 'constraints', 'mutable', 'readonly',
)
_CHECKED_NODE_ATTRS = frozenset({
    'borrow_alias', 'alias_mutable', 'readonly', 'mutable', 'origins',
    'arena_roots', 'arena_value_roots', 'arena_backing_binding',
    'arena_backing_storage', 'arena_kind', 'owner_provenance', 'binding',
    'live_before', 'live_after', 'deferred_live', 'allocator_effects',
    'owner_effects', 'return_origins', 'arena_return_params',
    'replaced_arena_roots', 'mut_place', 'mut_through',
})
_SORTED_CHECKED_NODE_ATTRS = tuple(sorted(_CHECKED_NODE_ATTRS))
_BINDING_LIST_KEYS = frozenset({
    'binding', 'origins', 'arena_roots', 'arena_value_roots',
    'arena_backing_binding', 'live_before', 'live_after', 'deferred_live',
    'replaced_arena_roots',
})
_BUILTIN_TYPES = frozenset(TYPES | NUMBERS | {'bool', 'void', 'array', 'slice', 'buffer', 'error', 'ref'})
_UNSUPPORTED = object()


def _is_digest(value):
    # str.strip leaves '' exactly when every character is a hexadecimal digit.
    return type(value) is str and len(value) == 64 and not value.strip('0123456789abcdef')


def _source_id(value):
    return (type(value) is tuple and len(value) == 4
            and all(type(part) is str and part for part in value))


def _primitive_tree(value):
    if value is None or type(value) in (str, int, bool, bytes):
        return True
    return type(value) is tuple and all(_primitive_tree(part) for part in value)


def _instance_id(value, source_id):
    if (type(value) is not tuple or len(value) != 2 or value[0] != source_id
            or type(value[1]) is not tuple):
        return False
    for substitution in value[1]:
        if (type(substitution) is not tuple or len(substitution) != 2
                or type(substitution[0]) is not str or not substitution[0]
                or not _primitive_tree(substitution[1])):
            return False
    return True


_WALKED_CONTAINERS = frozenset({Node, tuple, list, dict, set, frozenset})
# Exact types the walk acts on. A value of any other type is dropped unread.
_holds_nothing_walked = (_WALKED_CONTAINERS | {Ty}).isdisjoint
_only_ints = frozenset({int}).issuperset


def _walk_function(function):
    """Return a function's node walk and the names of every type it reaches.

    Nodes are visited depth first, each once, attributes before children,
    through list, tuple and dict values. Type names cover exactly what
    ``_iter_types(function)`` yields; containers the node walk skips (dict
    keys, sets, type operands) are scanned for types only.
    """
    nodes = []
    names = set()
    seen = set()
    pending = [function]
    types = []
    while pending:
        item = pending.pop()
        kind = type(item)
        if kind is Node:
            if id(item) in seen:
                continue
            seen.add(id(item))
            nodes.append(item)
            if item.children:
                pending.extend(reversed(item.children))
            # Push only values that can hold nodes or types; skipping
            # scalars leaves the node order unchanged.
            for value in reversed(item.attrs.values()):
                kind = type(value)
                if kind is Ty:
                    if id(value) not in seen:
                        seen.add(id(value))
                        names.add(value.name)
                        if value.elem is not None:
                            types.append(value.elem)
                        types.extend(value.args)
                elif kind is list:
                    # Liveness lists hold only binding numbers. Queueing one
                    # would pop every number just to drop it, so a list is
                    # queued only when an item is a node, type or container.
                    if not _holds_nothing_walked(map(type, value)):
                        pending.append(value)
                elif kind in _WALKED_CONTAINERS:
                    pending.append(value)
        elif kind is Ty:
            types.append(item)
        elif kind is tuple or kind is list:
            pending.extend(reversed(item))
        elif kind is dict:
            pending.extend(reversed(tuple(item.values())))
            types.extend(item)
        elif kind is set or kind is frozenset:
            types.append(item)
    # Every node already walked has had its type-bearing values queued, so
    # sharing ``seen`` only skips work already done.
    while types:
        item = types.pop()
        kind = type(item)
        if kind is Ty:
            if id(item) in seen:
                continue
            seen.add(id(item))
            names.add(item.name)
            if item.elem is not None:
                types.append(item.elem)
            types.extend(item.args)
        elif kind is Node:
            if id(item) in seen:
                continue
            seen.add(id(item))
            types.extend(item.children)
            types.extend(item.attrs.values())
        elif kind in (tuple, list, set, frozenset):
            types.extend(item)
        elif kind is dict:
            types.extend(item)
            types.extend(item.values())
    return tuple(nodes), names


def _iter_types(value, seen=None):
    if seen is None:
        seen = set()
    if type(value) is Ty:
        if id(value) not in seen:
            seen.add(id(value))
            yield value
            if value.elem is not None:
                yield from _iter_types(value.elem, seen)
            for argument in value.args:
                yield from _iter_types(argument, seen)
        return
    if type(value) is Node:
        if id(value) in seen:
            return
        seen.add(id(value))
        for child in value.children:
            yield from _iter_types(child, seen)
        for child in value.attrs.values():
            yield from _iter_types(child, seen)
        return
    if type(value) in (tuple, list, set, frozenset):
        for child in value:
            yield from _iter_types(child, seen)
    elif type(value) is dict:
        for key, child in value.items():
            yield from _iter_types(key, seen)
            yield from _iter_types(child, seen)


_SELF_FROZEN = frozenset({str, int, bool, bytes, type(None)})
# Binding facts in summary order, each with whether it names bindings.
_BINDING_FACT_KEYS = tuple((key, key in _BINDING_LIST_KEYS) for key in (
    'name', 'type', 'kind', 'parameter', 'mutable', 'origins',
    'arena_roots', 'arena_kind', 'arena_device_region', 'owner_provenance'))


def _freeze(value, *, binding_ids=None, key=None, types=None):
    """Convert supported checked facts to immutable tagged tuples.

    Unknown values return a sentinel so ``None`` stays a valid fact.
    ``types`` memoizes frozen types by identity for one summary walk; a
    type's form never depends on ``binding_ids`` or ``key``.
    """
    if value is None or type(value) in (str, int, bool, bytes):
        if key in _BINDING_LIST_KEYS and type(value) is int and value >= 0:
            return binding_ids.get(value, _UNSUPPORTED) if binding_ids is not None else _UNSUPPORTED
        return value
    # Exact type checks are disjoint, so the common list shape goes first.
    if type(value) in (list, tuple):
        if key in _BINDING_LIST_KEYS and binding_ids is not None:
            converted = []
            for item in value:
                if type(item) is int and item >= 0:
                    stable = binding_ids.get(item)
                    if stable is None:
                        return _UNSUPPORTED
                    converted.append(stable)
                else:
                    converted.append(_freeze(item, binding_ids=binding_ids, key=key, types=types))
            return tuple(converted)
        # Scalars freeze to themselves when no binding key applies.
        items = []
        for item in value:
            if type(item) not in _SELF_FROZEN:
                item = _freeze(item, binding_ids=binding_ids, types=types)
                if item is _UNSUPPORTED:
                    return _UNSUPPORTED
            items.append(item)
        return ('list' if type(value) is list else 'tuple'), tuple(items)
    if type(value) is float:
        return ('float', value.hex())
    if type(value) is Ty:
        if types is not None:
            frozen = types.get(id(value))
            if frozen is None:
                frozen = types[id(value)] = _freeze(value)
            return frozen
        size = _freeze(value.size, binding_ids=binding_ids, key='type_size')
        if value.size is not None and size is _UNSUPPORTED:
            return _UNSUPPORTED
        elem = _freeze(value.elem, binding_ids=binding_ids, key='type_elem')
        if value.elem is not None and elem is _UNSUPPORTED:
            return _UNSUPPORTED
        args = tuple(_freeze(item, binding_ids=binding_ids, key='type_arg')
                     for item in value.args)
        if any(item is _UNSUPPORTED for item in args):
            return _UNSUPPORTED
        return ('type', value.name, elem, size, args)
    if type(value) is Affine:
        return ('affine', value.constant, tuple(value.terms))
    if type(value) in (set, frozenset):
        items = []
        for item in value:
            if key in _BINDING_LIST_KEYS and type(item) is int and item >= 0:
                stable = binding_ids.get(item) if binding_ids is not None else None
                if stable is None:
                    return _UNSUPPORTED
                items.append(stable)
            else:
                items.append(_freeze(item, binding_ids=binding_ids, key=key, types=types))
        if any(item is _UNSUPPORTED for item in items):
            return _UNSUPPORTED
        return ('set', tuple(sorted(items, key=repr)))
    if type(value) is dict:
        items = []
        for item_key, item_value in value.items():
            frozen_key = (item_key if type(item_key) in _SELF_FROZEN else
                          _freeze(item_key, binding_ids=binding_ids, types=types))
            frozen_value = _freeze(item_value, binding_ids=binding_ids, key=item_key, types=types)
            if frozen_key is _UNSUPPORTED or frozen_value is _UNSUPPORTED:
                return _UNSUPPORTED
            items.append((frozen_key, frozen_value))
        return ('dict', tuple(items))
    return _UNSUPPORTED


def _source_metadata(node, *, require_instance=False):
    attrs = node.attrs
    source_id = attrs.get('source_declaration_id')
    signature = attrs.get('source_signature_sha256')
    body = attrs.get('source_body_sha256')
    location = attrs.get('source_location_sha256')
    instance = attrs.get('function_instance_id')
    if (not _source_id(source_id) or not _is_digest(signature)
            or not _is_digest(body) or not _is_digest(location)
            or require_instance and not _instance_id(instance, source_id)):
        return None
    if instance is not None and not _instance_id(instance, source_id):
        return None
    generic = None
    if instance is not None and instance[1]:
        generic = GenericSourceDependency(source_id, signature, body)
    return source_id, instance, signature, body, location, generic


def _layout_id(node, name):
    metadata = _source_metadata(node)
    if metadata is None:
        return None
    source_id, _, _, _, _, _ = metadata
    display = node.attrs.get('display_name')
    instance = (source_id, ('display', display)) if type(display) is str else (source_id, ())
    return name, instance


def _record_layout_edges(ir, name):
    targets, reasons = [], set()
    for field in ir.records[name].children:
        for ty in _iter_types(field.attrs.get('type')):
            if ty.name in ir.records:
                targets.append(ty.name)
            elif ty.name in ir.contexts:
                reasons.add('context layout dependency')
            elif ty.name not in _BUILTIN_TYPES:
                reasons.add('unresolved descendant layout')
    return tuple(targets), frozenset(reasons)


def _layout_dependencies(ir, type_names, layout_map, fallback, record_edges):
    pending = set()
    for name in type_names:
        if name in ir.records:
            pending.add(name)
        elif name in ir.contexts:
            fallback.add('context layout dependency')
        elif name not in _BUILTIN_TYPES:
            fallback.add('unresolved type layout')
    result = {}
    visited = set()
    while pending:
        name = pending.pop()
        if name in visited:
            continue
        visited.add(name)
        layout = layout_map.get(name)
        if layout is None:
            fallback.add('missing stable record layout identity')
            continue
        result[layout.instance_id] = layout
        # Cache only each declaration's immediate edges, within this request.
        # Reachability, insertion order and layout-identity collision handling
        # remain per function; incomplete layouts still stop before field scans.
        edges = record_edges.get(name)
        if edges is None:
            edges = record_edges[name] = _record_layout_edges(ir, name)
        targets, reasons = edges
        for target in targets:
            pending.add(target)
        fallback.update(reasons)
    return tuple(result[key] for key in sorted(result, key=repr))


def _record_layouts(ir):
    result = {}
    for name, node in ir.records.items():
        if node.attrs.get('intrinsic'):
            continue
        metadata = _source_metadata(node)
        if metadata is None:
            continue
        source_id, _, signature, body, _, _ = metadata
        fields = []
        invalid = False
        for field in node.children:
            field_type = field.attrs.get('type')
            frozen_type = _freeze(field_type)
            if frozen_type is _UNSUPPORTED:
                invalid = True
                break
            alignment = field.attrs.get('align')
            fields.append((field.kind, field.value, frozen_type) + ((('align', alignment),) if alignment else ()))
        if invalid:
            continue
        display = node.attrs.get('display_name')
        instance_id = (source_id, ('display', display)) if type(display) is str else (source_id, ())
        result[name] = RecordLayoutDependency(instance_id, source_id, signature, body, tuple(fields))
    return result


def _binding_index(ir):
    result, by_instance = {}, {}
    # Bindings of one function share its instance tuple; validate each
    # object once. The IR keeps every keyed object alive, so ids are stable.
    valid_instances = {}
    for identity, info in ir.binding_info.items():
        instance = info.get('function_instance_id') if type(info) is dict else None
        ordinal = info.get('local_ordinal') if type(info) is dict else None
        valid = valid_instances.get(id(instance))
        if valid is None:
            valid = valid_instances[id(instance)] = bool(
                type(instance) is tuple and len(instance) == 2
                and _source_id(instance[0]) and _primitive_tree(instance))
        if valid and type(ordinal) is int and ordinal >= 0:
            result[identity] = StableBindingRef(instance, ordinal)
            by_instance.setdefault(instance, []).append((identity, info))
    return result, {instance: tuple(entries) for instance, entries in by_instance.items()}


def _checked_facts(function, nodes, binding_ids, local_binding_info, fallback, types=None):
    facts = []
    for key in _CHECKED_FUNCTION_ATTRS:
        if key not in function.attrs:
            continue
        frozen = _freeze(function.attrs[key], binding_ids=binding_ids, key=key, types=types)
        if frozen is _UNSUPPORTED:
            fallback.add('unsupported checked function attribute: ' + key)
        else:
            facts.append(('function', key, frozen))
    # Nodes of one kind repeat a few attribute layouts. The checked keys of a
    # layout, in sorted order, depend only on its keys, so they are selected
    # once per layout within this call.
    layouts = {}
    # Liveness lists repeat from one statement to the next. Lists of plain
    # binding numbers are converted once per distinct content in this call and
    # the converted tuple is shared; ``_freeze`` gives the same value each time.
    stable_lists = {}
    stable_binding = binding_ids.__getitem__ if binding_ids is not None else None
    for node in nodes:
        attrs = node.attrs
        if not attrs:
            continue
        layout = tuple(attrs)
        present = layouts.get(layout)
        if present is None:
            present = layouts[layout] = tuple(
                (key, key in _BINDING_LIST_KEYS)
                for key in sorted(_CHECKED_NODE_ATTRS.intersection(layout)))
        if not present:
            continue
        selected = []
        for key, binding_key in present:
            frozen = attrs[key]
            kind = type(frozen)
            # A scalar is its own frozen form unless it names a binding.
            # The two branches after it give what _freeze gives for a binding
            # number and for a list of them; _freeze decides everything else.
            if kind in _SELF_FROZEN:
                if binding_key and kind is int and frozen >= 0:
                    frozen = (binding_ids.get(frozen, _UNSUPPORTED)
                              if binding_ids is not None else _UNSUPPORTED)
                    if frozen is _UNSUPPORTED:
                        fallback.add('unsupported checked node attribute: ' + key)
                        continue
            elif (binding_key and kind is list and stable_binding is not None
                    and _only_ints(map(type, frozen))):
                content = tuple(frozen)
                frozen = stable_lists.get(content)
                if frozen is None:
                    if not content or min(content) >= 0:
                        try:
                            frozen = tuple(map(stable_binding, content))
                        except KeyError:
                            frozen = _UNSUPPORTED
                    else:
                        # A negative number is kept as it is.
                        frozen = _freeze(content, binding_ids=binding_ids, key=key, types=types)
                    stable_lists[content] = frozen
                if frozen is _UNSUPPORTED:
                    fallback.add('unsupported checked node attribute: ' + key)
                    continue
            else:
                frozen = _freeze(frozen, binding_ids=binding_ids, key=key, types=types)
                if frozen is _UNSUPPORTED:
                    fallback.add('unsupported checked node attribute: ' + key)
                    continue
            selected.append((key, frozen))
        if selected:
            facts.append(('node', node.kind, tuple(selected)))
    local_bindings = []
    for identity, info in local_binding_info:
        if type(info) is dict:
            ordinal = info.get('local_ordinal')
            if type(ordinal) is not int or ordinal < 0:
                fallback.add('binding lacks stable local ordinal')
                continue
            entry = []
            for key, binding_key in _BINDING_FACT_KEYS:
                if key not in info:
                    continue
                frozen = info[key]
                kind = type(frozen)
                if kind not in _SELF_FROZEN or binding_key and kind is int and frozen >= 0:
                    frozen = _freeze(frozen, binding_ids=binding_ids, key=key, types=types)
                    if frozen is _UNSUPPORTED:
                        fallback.add('unsupported binding fact: ' + key)
                        continue
                entry.append((key, frozen))
            local_bindings.append((ordinal, tuple(entry)))
    if local_bindings:
        facts.append(('bindings', tuple(sorted(local_bindings))))
    return tuple(facts)


def _function_calls(nodes, ir, fallback):
    direct = []
    for node in nodes:
        if node.kind == 'function_ref':
            # Taking a value depends on the function's signature like a call does.
            direct.append(('function', node.value))
            continue
        if node.kind != 'call':
            continue
        name = node.attrs.get('callee')
        if type(name) is not str:
            fallback.add('call lacks resolved callee')
            continue
        if name in ir.functions or name in ir.foreign_functions:
            direct.append(('function', name))
        elif name in RESERVED_DECLARATIONS or name in NUMERIC_INTRINSICS:
            direct.append(('builtin', name))
        else:
            fallback.add('unresolved call target: ' + name)
    return tuple(dict.fromkeys(direct))


def _propagate_incomplete_dependencies(direct_names, fallback_by_function):
    pending = [name for name, reasons in fallback_by_function.items() if reasons]
    if not pending:
        return
    callers = {}
    for name, targets in direct_names.items():
        for target in targets:
            callers.setdefault(target, []).append(name)
    while pending:
        for caller in callers.get(pending.pop(), ()):
            reasons = fallback_by_function[caller]
            # Seeded functions are already scheduled. Every other function is
            # scheduled only when its fallback set first becomes nonempty.
            if not reasons:
                pending.append(caller)
            reasons.add('callee has incomplete checked dependencies')


def _transitive_closures(direct_names, wanted):
    """Map each wanted name to the names it reaches, sorted, excluding itself.

    Strongly connected components are condensed with an iterative Tarjan
    walk (long call chains need no Python recursion). Each component's
    reachable set is one integer bitset over the sorted names, built once
    from its successors and shared by every member, so set bits read out in
    name order without a per-caller sort.
    """
    order = sorted(direct_names)
    bit = {name: 1 << position for position, name in enumerate(order)}
    index, low, on_stack, component = {}, {}, set(), {}
    stack, reach, full = [], [], []
    counter = 0
    for root in wanted:
        if root in index:
            continue
        index[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on_stack.add(root)
        work = [(root, iter(direct_names[root]))]
        while work:
            node, edges = work[-1]
            for target in edges:
                if target not in index:
                    index[target] = low[target] = counter
                    counter += 1
                    stack.append(target)
                    on_stack.add(target)
                    work.append((target, iter(direct_names[target])))
                    break
                if target in on_stack and index[target] < low[node]:
                    low[node] = index[target]
            else:
                work.pop()
                if work:
                    parent = work[-1][0]
                    if low[node] < low[parent]:
                        low[parent] = low[node]
                if low[node] != index[node]:
                    continue
                members = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    members.append(member)
                    if member == node:
                        break
                identity = len(reach)
                for member in members:
                    component[member] = identity
                # Every successor is in this component or a finished one.
                member_bits = reached = 0
                cyclic = len(members) > 1
                for member in members:
                    member_bits |= bit[member]
                    for target in direct_names[member]:
                        target_component = component[target]
                        if target_component == identity:
                            cyclic = True
                        else:
                            reached |= full[target_component]
                if cyclic:
                    reached |= member_bits
                reach.append(reached)
                full.append(reached | member_bits)
    result = {}
    for name in wanted:
        digits = bin(reach[component[name]] & ~bit[name])[:1:-1]
        names = []
        position = digits.find('1')
        while position >= 0:
            names.append(order[position])
            position = digits.find('1', position + 1)
        result[name] = names
    return result


def checked_function_dependencies(ir):
    """Extract immutable per-function checked dependencies from a completed IR.

    Missing/ambiguous producer IDs, unresolved edges, unknown checked metadata,
    contexts, or unsupported layouts set ``whole_program_fallback``. This routine
    never treats syntax hashes alone as proof that a function is reusable.
    """
    return _checked_function_dependencies(ir)


def _reachable_calls(ir, roots, walks, fallback_by_function):
    """Resolve the calls of ``roots`` and of every function they reach.

    A foreign declaration ends the search, as it does when references are
    built. Call fallback reasons are recorded for exactly the resolved names.
    """
    calls = {}
    pending = list(roots)
    while pending:
        name = pending.pop()
        if name in calls:
            continue
        calls[name] = targets = _function_calls(walks[name][0], ir, fallback_by_function[name])
        pending.extend(target for kind, target in targets
                       if kind == 'function' and target not in ir.foreign_functions)
    return calls


def _checked_function_dependencies(ir, *, select=None):
    """Extract global evidence before materializing the requested summaries.

    Every function is walked and identified before ``select`` runs, so
    malformed metadata and duplicate identities anywhere are still seen. A
    summary depends only on its function and the functions that one reaches;
    calls, layouts and checked facts are extracted for those alone.
    """
    program_fallback = set()
    if getattr(ir, 'source_native_only_token', None) is not None:
        program_fallback.add('native-only source')
    if ir.native_providers:
        # Provider contracts span functions and need whole-program proof.
        program_fallback.add('native provider state')

    layouts = _record_layouts(ir)
    record_edges = {}
    binding_ids, binding_info_by_instance = _binding_index(ir)
    metadata = {}
    walks = {}
    fallback_by_function = {}
    ids_by_function = {}
    for name, function in ir.functions.items():
        fallback = set(program_fallback)
        info = _source_metadata(function, require_instance=True)
        if info is None:
            fallback.add('function lacks stable source/instance metadata')
            metadata[name] = None
        else:
            metadata[name] = info
            ids_by_function[name] = info[1]
        if function.attrs.get('using') is not None:
            fallback.add('ambient context dependency')
        # Call edges, checked facts and layout types share one walk.
        walks[name] = _walk_function(function)
        fallback_by_function[name] = fallback

    id_owners = {}
    for name, instance in ids_by_function.items():
        id_owners.setdefault(instance, []).append(name)
    for owners in id_owners.values():
        if len(owners) > 1:
            for name in owners:
                fallback_by_function[name].add('duplicate function instance identity')

    selected = [name for name, function in ir.functions.items()
                if select is None or select(name, function)]
    calls = _reachable_calls(ir, selected, walks, fallback_by_function)
    layouts_by_function = {}
    facts_by_function = {}
    # The IR keeps every type alive for this walk, so identities stay unique.
    types = {}
    for name in calls:
        nodes, type_names = walks.pop(name)
        fallback = fallback_by_function[name]
        layouts_by_function[name] = _layout_dependencies(ir, type_names, layouts, fallback, record_edges)
        info = metadata[name]
        instance = info[1] if info is not None else None
        local_binding_info = binding_info_by_instance.get(instance, ())
        facts_by_function[name] = _checked_facts(
            ir.functions[name], nodes, binding_ids, local_binding_info, fallback, types)

    function_refs = {}

    def function_ref(name):
        cached = function_refs.get(name)
        if cached is not None:
            return cached
        info = metadata.get(name)
        if info is None:
            return None
        source_id, instance, signature, body, _, generic = info
        if instance is None:
            return None
        result = FunctionDependencyRef(
            instance, signature, body, generic,
            layouts_by_function[name], facts_by_function[name])
        function_refs[name] = result
        return result

    direct_refs = {}
    direct_names = {}
    for name, targets in calls.items():
        refs, resolved_names = [], []
        for kind, target_name in targets:
            if kind == 'builtin':
                refs.append(ExternalCallDependency(kind, target_name))
                continue
            if target_name in ir.foreign_functions:
                foreign = ir.foreign_functions[target_name]
                info = _source_metadata(foreign)
                if info is None:
                    fallback_by_function[name].add('foreign callee lacks stable source metadata')
                    continue
                source_id, instance, signature, body, _, generic = info
                if instance is None:
                    instance = (source_id, ())
                refs.append(FunctionDependencyRef(instance, signature, body, generic, (), ()))
                continue
            target_ref = function_ref(target_name)
            if target_ref is None:
                fallback_by_function[name].add('callee lacks stable function identity')
                continue
            refs.append(target_ref)
            resolved_names.append(target_name)
        direct_refs[name] = tuple(refs)
        direct_names[name] = tuple(resolved_names)

    _propagate_incomplete_dependencies(direct_names, fallback_by_function)

    # Reached functions supply facts, identities, edges and fallback evidence
    # for the selected functions even when they have no summary themselves.
    closures = _transitive_closures(direct_names, selected)
    summaries = {}
    for name in selected:
        info = metadata.get(name)
        transitive = tuple(
            ref for target in closures[name]
            if (ref := function_ref(target)) is not None
        )
        if info is None:
            source_id = instance = signature = body = location = generic = None
        else:
            source_id, instance, signature, body, location, generic = info
        summaries[name] = FunctionDependencySummary(
            name, source_id, instance, signature, body, location,
            direct_refs[name], transitive, layouts_by_function[name], generic,
            facts_by_function[name], bool(fallback_by_function[name]),
            tuple(sorted(fallback_by_function[name])),
        )
    return summaries
