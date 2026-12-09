"""Detect the optional hosted Arena runtime without altering domain-free output."""
from frontend import Node, Ty


def uses_arena(ir):
    pending = list(ir.functions.values())
    seen = set()
    while pending:
        value = pending.pop()
        if isinstance(value, (Node, dict, list, tuple)):
            if id(value) in seen: continue
            seen.add(id(value))
        if isinstance(value, Ty):
            if value.name in {'Arena', 'Allocator', 'SystemAllocator', 'NativeAllocator'}: return True
            if value.elem is not None:
                pending.append(value.elem)
            pending.extend(value.args)
        elif isinstance(value, Node):
            if value.kind == 'call' and value.children[0].value in {
                    'arena', 'arena_from_slice', 'arena_reserve', 'arena_remaining', 'arena_reset',
                    'system_allocator', 'allocator_reserve', 'allocator_bytebuf_with_capacity'}:
                return True
            pending.extend(value.children)
            pending.extend(value.attrs.values())
        elif isinstance(value, dict): pending.extend(value.values())
        elif isinstance(value, (list, tuple)): pending.extend(value)
    return False


def uses_fixed_regions(ir):
    """Whether a source constructor needs addressable raw byte backing."""
    from frontend import expression_children
    pending = list(ir.functions.values())
    while pending:
        node = pending.pop()
        if node.kind == 'call' and node.children[0].value == 'arena_from_slice': return True
        pending.extend(expression_children(node))
        pending.extend(node.attrs.get('body', ()))
        pending.extend(node.attrs.get('else', ()))
    return False


def uses_allocator_authority(ir):
    from frontend import expression_children
    pending = list(ir.functions.values())
    while pending:
        node = pending.pop()
        if node.kind == 'call' and node.children[0].value in {'system_allocator', 'allocator_reserve', 'allocator_bytebuf_with_capacity'}: return True
        if any(p.attrs['type'].name in {'Allocator', 'SystemAllocator', 'NativeAllocator'} for p in node.attrs.get('params', ())): return True
        pending.extend(expression_children(node))
        pending.extend(node.attrs.get('body', ()))
        pending.extend(node.attrs.get('else', ()))
    return False


def uses_native_providers(ir):
    """Declarations remain features even when unused; no scalar import needed."""
    return bool(getattr(ir, 'native_providers', {}))
