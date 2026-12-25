"""Detect the optional hosted Arena runtime without altering domain-free output."""
from dataclasses import replace

from crank_lang.frontend.error_handlers import nodes_of
from crank_lang.frontend.frontend import ALLOCATOR_FORMS, Node, Ty, TYPE_OPERAND_POSITIONS
from crank_lang.ir.allocator_lowering import BORROWED, MAKING, system_heap_only
from crank_lang.backends.shared.backend_cleanup import destruction_functions
from crank_lang.semantics.host_uses import HostUses

_ARENA_TYPES = frozenset({'Arena', 'Allocator', 'SystemAllocator', 'NativeAllocator'})
_ARENA_CALLS = frozenset({
    'arena', 'arena_from_slice', 'arena_from_address', 'arena_reserve', 'arena_remaining', 'arena_reset',
    'system_allocator', 'allocator_of', *ALLOCATOR_FORMS.values(), 'allocator_byte_builder_with_capacity',
    'allocator_read_stdin', 'allocator_read_file', 'os.args', 'os.env'})
_AUTHORITY_CALLS = frozenset({'system_allocator', 'allocator_of', *ALLOCATOR_FORMS.values(),
                              'allocator_byte_builder_with_capacity',
                              'allocator_read_stdin', 'allocator_read_file', 'os.args', 'os.env'})
_OTHER_STORAGE = frozenset({'arena', 'arena_from_slice', 'arena_from_address', 'os.args', 'os.env', 'allocator_read_file'})
_AUTHORITY_TYPES = frozenset({'Allocator', 'SystemAllocator', 'NativeAllocator'})
_REGION_CALLS = frozenset({'arena_from_slice', 'arena_from_address'})
# The attributes that _region_and_authority reads.
_WALKED_ATTRS = frozenset({'params', 'fields', 'body', 'else'})
# Walk categories by exact class, resolved once per class with isinstance.
_SKIP, _TYPE, _NODE, _DICT, _SEQUENCE = range(5)
# Exact classes of attribute values that hold nothing to walk.
_LEAVES = frozenset({str, bool, int, float, type(None)})


def _category(cls):
    if issubclass(cls, Ty):
        return _TYPE
    if issubclass(cls, Node):
        return _NODE
    if issubclass(cls, dict):
        return _DICT
    if issubclass(cls, (list, tuple)):
        return _SEQUENCE
    return _SKIP


def signature_uses_arena(ir):
    """Whether a parameter or return type reaches an arena type.

    Signature types are reachable from their function, so a hit here is a
    hit of the full walk; a miss proves nothing.
    """
    pending = []
    for function in ir.functions.values():
        attrs = function.attrs
        pending.append(attrs.get('return'))
        for parameter in attrs.get('params', ()):
            if type(parameter) is Node:
                pending.append(parameter.attrs.get('type'))
    seen = set()
    while pending:
        value = pending.pop()
        if type(value) is not Ty or id(value) in seen:
            continue
        seen.add(id(value))
        if value.name in _ARENA_TYPES:
            return True
        if value.elem is not None:
            pending.append(value.elem)
        pending.extend(value.args)
    return False


def uses_arena(ir):
    # Arena programs usually pass an arena or allocator through a signature.
    if signature_uses_arena(ir):
        return True
    # Reachability is order-independent, so each type, node and container
    # is read once. A type or scalar of an attribute is read where it is
    # met and a list is queued without its scalars; none of them is queued.
    pending = list(ir.functions.values())
    seen = set()
    clean = set()  # ids of the types that reach no arena type
    categories = {}
    leaves = _LEAVES
    while pending:
        value = pending.pop()
        cls = type(value)
        if cls is not Node:
            category = categories.get(cls)
            if category is None:
                category = categories[cls] = _category(cls)
            if category is _SKIP:
                continue
            if category is _TYPE:
                if id(value) not in clean:
                    if _arena_type(value): return True
                    clean.add(id(value))
                continue
            if category is not _NODE:
                if id(value) not in seen:
                    seen.add(id(value))
                    pending.extend(value.values() if category is _DICT else value)
                continue
        if id(value) in seen:
            continue
        seen.add(id(value))
        children = value.children
        if value.kind == 'call' and children[0].value in _ARENA_CALLS:
            return True
        if children: pending.extend(children)
        for item in value.attrs.values():
            cls = type(item)
            if cls is Ty:
                if id(item) not in clean:
                    if _arena_type(item): return True
                    clean.add(id(item))
            elif cls is list:
                if item and id(item) not in seen:
                    seen.add(id(item))
                    pending.extend([part for part in item if type(part) not in leaves])
            elif cls not in leaves: pending.append(item)
    return False


def reached_program(ir, keep=(), graph=None):
    """The program without the functions that main, the exports and the tests never reach.

    Naming one type of a module loads its functions too: io.Error brings
    io.read_stream, whose Allocator must not choose the runtime of the program,
    and io.write_stream, whose host functions the program must not ask for.
    Returns ir itself without a root, or when all are reached. keep names the
    functions that only the backend calls; graph is a HostUses of ir to read.
    """
    functions = ir.functions
    roots = [*({'main'} & functions.keys()), *ir.exports.values(), *(fn.value for fn in ir.tests)]
    if not roots:
        return ir
    callbacks = [name for name, fn in ir.foreign_functions.items() if fn.attrs.get('callback')]
    graph = graph or HostUses(ir)
    reached = graph.reachable([*roots, *callbacks, *keep])
    destroying = destruction_functions(ir, reached)
    if len(reached) + len(destroying) == len(functions):
        return ir
    if destroying: reached |= destruction_functions(ir, reached, _records_named(ir, reached, graph.made))
    return replace(ir, functions={name: fn for name, fn in functions.items() if name in reached},
                   task_functions=ir.task_functions & reached)


def _records_named(ir, names, made):
    """The records and enums that these functions take, return or make in a literal, with those that their fields hold.

    A value of another type can only be a part of one that a container of these holds, which names its type as well."""
    found, seen = set(), set()
    pending = [Ty(name) for function in names if function in made for name in made[function]]
    for name in names:
        attrs = ir.functions[name].attrs
        pending.append(attrs['return'])
        pending.extend(param.attrs['type'] for param in attrs['params'])
    while pending:
        ty = pending.pop()
        if ty in seen: continue
        seen.add(ty)
        pending.extend(part for part in (ty.elem, ty.size, *ty.args) if type(part) is Ty)
        if ty.name in ir.records and ty.name not in found:
            found.add(ty.name)
            pending.extend(field.attrs['type'] for field in ir.records[ty.name].children)
    return found


def without_unused_arena(ir):
    """The reached program when it needs no arena runtime, else ir itself."""
    reached, arena = direct_heap_calls(reached_program(ir))
    return ir if arena else reached


def direct_heap_calls(ir):
    """(program, whether it needs the arena runtime), by one walk of each function.

    Where every Allocator can only be the system heap the program is that of
    system_heap_only, else ir itself.
    """
    if uses_native_providers(ir): return ir, uses_arena(ir)
    holders = set()   # the functions that make or are lent the system heap
    types, categories = {}, {}
    leaves = _LEAVES
    for name, function in ir.functions.items():
        holds = any(parameter.attrs['type'].name in BORROWED for parameter in function.attrs['params'])
        arena = False
        pending, seen = [function], set()
        while pending:
            value = pending.pop()
            cls = type(value)
            if cls is Node: category = _NODE
            else:
                category = categories.get(cls)
                if category is None: category = categories[cls] = _category(cls)
                if category is _SKIP: continue
                if category is _TYPE:
                    if not arena:
                        arena = types.get(id(value))
                        if arena is None: arena = types[id(value)] = _arena_type(value)
                    continue
            if id(value) in seen: continue
            seen.add(id(value))
            if category is _NODE:
                children = value.children
                if value.kind == 'call':
                    callee = children[0].value
                    if callee in _ARENA_CALLS:
                        if _other_storage(callee, value): return ir, True
                        arena = True
                        if callee in MAKING: holds = True
                if children: pending.extend(children)
                # A type of an attribute is read here, a scalar is skipped and a
                # list is queued without its scalars; none of them is queued.
                for item in value.attrs.values():
                    cls = type(item)
                    if cls is Ty:
                        if not arena:
                            arena = types.get(id(item))
                            if arena is None: arena = types[id(item)] = _arena_type(item)
                    elif cls is list:
                        if item and id(item) not in seen:
                            seen.add(id(item))
                            pending.extend([part for part in item if type(part) not in leaves])
                    elif cls not in leaves: pending.append(item)
            elif category is _DICT: pending.extend(value.values())
            else: pending.extend(value)
        if holds: holders.add(name)
        elif arena: return ir, True
    if not holders: return ir, False
    direct = system_heap_only(ir, holders)
    if uses_arena(replace(direct, functions={name: direct.functions[name] for name in holders})): return ir, True
    return direct, False


def _arena_type(ty):
    return ty.name in _ARENA_TYPES or (ty.elem is not None and _arena_type(ty.elem)) or any(map(_arena_type, ty.args))


def _other_storage(callee, call):
    """Whether the call takes storage elsewhere, or has no form without an allocator."""
    # allocator, read failure, too large: system_heap_only keeps the two causes.
    if callee == 'allocator_read_stdin': return len(call.children) != 4
    # The check of an index must stay.
    if callee == 'allocator_of': return any(part.kind == 'index' for part in nodes_of(call.children[1]))
    return callee in _OTHER_STORAGE


def _region_and_authority(functions, region, authority):
    """Walk runtime operands once for fixed-region and authority use.

    Each flag keeps its own walk's semantics: once found it is not tested
    again, and both walks visit the same nodes in the same order.
    """
    pending = list(functions)
    while pending and not (region and authority):
        node = pending.pop()
        children = node.children
        if node.kind == 'call':
            callee = children[0].value
            if not region and callee in _REGION_CALLS:
                region = True
            if not authority and callee in _AUTHORITY_CALLS:
                authority = True
                if region:
                    break
            type_index = 0 if callee == 'native_allocator' else TYPE_OPERAND_POSITIONS.get(callee)
            children = children[1:]
            if type_index is not None:
                children = [child for index, child in enumerate(children) if index != type_index]
        attrs = node.attrs
        # Most nodes hold none of the four attributes this walk reads.
        if _WALKED_ATTRS.isdisjoint(attrs):
            if children: pending.extend(children)
            continue
        if not authority:
            params = attrs.get('params')
            if params and any(p.attrs['type'].name in _AUTHORITY_TYPES for p in params):
                authority = True
        pending.extend(children)
        # Same order as before: operands, then fields, body and else.
        fields = attrs.get('fields')
        if fields: pending.extend(fields.values())
        body = attrs.get('body')
        if body: pending.extend(body)
        other = attrs.get('else')
        if other: pending.extend(other)
    return region, authority


def uses_fixed_regions(ir):
    """Whether a source constructor needs addressable raw byte backing."""
    return _region_and_authority(ir.functions.values(), False, True)[0]


def uses_allocator_authority(ir):
    return _region_and_authority(ir.functions.values(), True, False)[1]


def uses_regions_and_authority(ir, contents=None):
    """(uses_fixed_regions(ir), uses_allocator_authority(ir)).

    contents is emitted_c._FunctionContents of a session, which may know the answer of a function already."""
    if contents is None: return _region_and_authority(ir.functions.values(), False, False)
    region = authority = False
    for function in ir.functions.values():
        found = contents.kept("regions", function)
        if found is None:
            found = _region_and_authority((function,), False, False)
            contents.keep("regions", function, found)
        region, authority = region or found[0], authority or found[1]
    return region, authority


def uses_native_providers(ir):
    """Declarations remain features even when unused; no scalar import needed."""
    return bool(getattr(ir, 'native_providers', {}))
