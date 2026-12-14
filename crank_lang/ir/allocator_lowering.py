"""Give each allocating builtin the operation of its provider.

Source names an allocator in every call: buffer(T, mut heap, n). With a local of
type SystemAllocator the provider is known here, so the call becomes the heap
operation, buffer(T, n), and a handle that nothing else reads is left out: naming
the system heap costs nothing. Any other allocator becomes the first argument of
the allocator operation, allocator_buffer(mut a, T, n). The checker names the
functions that have such a call, so the others are not read again.
"""
from crank_lang.frontend.error_handlers import nodes_of
from crank_lang.frontend.frontend import ALLOCATOR_FORMS, ALLOCATOR_POSITIONS


def _heap_handle(node):
    return (node.kind == "bind" and node.children and node.children[0].kind == "call"
            and node.children[0].children[0].value == "system_allocator")


def lower_allocators(ir, allocating):
    for name, function in ir.functions.items():
        if name not in allocating: continue
        nodes = list(nodes_of(function))
        released = set()
        for node in nodes:
            if node.kind != "call" or node.children[0].value not in ALLOCATOR_FORMS: continue
            callee = node.children[0]
            at = ALLOCATOR_POSITIONS[callee.value] + 1
            provider = node.children[at].attrs.get("allocator_provider_type") if at < len(node.children) else None
            if provider is None: continue  # lowered before, when its function was first compiled
            allocator = node.children.pop(at)
            if provider.name == "SystemAllocator":
                released.add(allocator.children[0].value)
            else:
                callee.value = ALLOCATOR_FORMS[callee.value]
                node.attrs["callee"] = callee.value
                node.children.insert(1, allocator)
        if not released: continue
        handles = [node for node in nodes if _heap_handle(node) and node.value in released]
        released -= {node.value for node in nodes_of(function) if node.kind == "name"}
        unused = {id(node) for node in handles if node.value in released}
        if not unused: continue
        for node in nodes:
            for body in (node.children, *(part for part in node.attrs.values() if type(part) is list)):
                if any(id(statement) in unused for statement in body):
                    body[:] = [statement for statement in body if id(statement) not in unused]
