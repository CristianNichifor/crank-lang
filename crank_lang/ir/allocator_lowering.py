"""Give each allocating builtin the operation of its provider.

Source names an allocator in every call: buffer(T, mut heap, n). With a local of
type SystemAllocator the provider is known here, so the call becomes the heap
operation, buffer(T, n), and a handle that nothing else reads is left out: naming
the system heap costs nothing. Any other allocator becomes the first argument of
the allocator operation, allocator_buffer(mut a, T, n), and an Arena that of its
direct one where the IR has it (ARENA_FORMS). The checker names the
functions that have such a call, so the others are not read again.
"""
from copy import deepcopy
from dataclasses import replace

from crank_lang.frontend.error_handlers import nodes_of
from crank_lang.frontend.frontend import ALLOCATOR_FORMS, ALLOCATOR_NAMES, ALLOCATOR_POSITIONS, ARENA_FORMS, Node, Ty


# The calls that name an allocator in the source and can lose it here.
_NAMING = {*ALLOCATOR_FORMS, "arena", "allocator_read_stdin"}


def _heap_handle(node):
    return (node.kind == "bind" and node.children and node.children[0].kind == "call"
            and node.children[0].children[0].value == "system_allocator")


def lower_allocators(ir, allocating):
    for name, function in ir.functions.items():
        if name not in allocating: continue
        nodes = list(nodes_of(function))
        released = set()
        for node in nodes:
            if node.kind != "call" or node.children[0].value not in _NAMING: continue
            callee = node.children[0]
            at = ALLOCATOR_POSITIONS.get(callee.value, 0) + 1
            provider = node.children[at].attrs.get("allocator_provider_type") if at < len(node.children) else None
            if provider is None: continue  # lowered before, when its function was first compiled
            if callee.value == "allocator_read_stdin":
                if provider.name != "SystemAllocator" or len(node.children) != 2: continue  # the IR's form already
                callee.value = node.attrs["callee"] = "read_stdin"
            allocator = node.children.pop(at)
            if provider.name == "SystemAllocator":
                released.add(allocator.children[0].value)
            else:
                direct = ARENA_FORMS.get(callee.value) if provider.name == "Arena" else None
                callee.value = node.attrs["callee"] = direct or ALLOCATOR_FORMS[callee.value]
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


_BORROWED = {"Allocator", "SystemAllocator"}
_MAKING = {"system_allocator", "allocator_of"}
# Other sources of storage, and the host calls that have no form without an allocator.
_OTHER = {"arena", "arena_from_slice", "arena_from_address", "native_allocator", "os.args", "os.env", "allocator_read_file"}


def system_heap_only(ir):
    """ir with direct heap calls where every Allocator can only be the system heap, else ir itself.

    A library constructor takes its allocator as an argument. In a program that makes
    no arena and has no other provider that argument says nothing, so it becomes a
    zero, and the program needs neither the arena runtime nor block headers.
    """
    touched = set()
    for name, function in ir.functions.items():
        if any(parameter.attrs["type"].name in _BORROWED for parameter in function.attrs["params"]): touched.add(name)
        for node in nodes_of(function):
            if node.kind != "call": continue
            callee = node.children[0].value
            if callee in _OTHER or (callee == "allocator_read_stdin" and len(node.children) != 2): return ir
            if callee in _MAKING: touched.add(name)
            # The check of an index must stay.
            if callee == "allocator_of" and any(part.kind == "index" for part in nodes_of(node.children[1])): return ir
    functions = dict(ir.functions)
    for name in touched:
        function = functions[name] = deepcopy(ir.functions[name])
        for parameter in function.attrs["params"]:
            if parameter.attrs["type"].name in _BORROWED: parameter.attrs.update(type=Ty("usize"), mutable=False)
        for node in list(nodes_of(function)):
            for body in (node.children, *(part for part in node.attrs.values() if type(part) is list)):
                if any(_makes_authority(statement) for statement in body):
                    body[:] = [statement for statement in body if not _makes_authority(statement)]
            if node.kind != "call": continue
            callee = node.children[0]
            node.attrs.pop("allocator_injections", None)
            if callee.value in ir.functions:
                for index, parameter in enumerate(ir.functions[callee.value].attrs["params"], 1):
                    if parameter.attrs["type"].name in _BORROWED:
                        node.children[index] = Node("literal", node.children[index].token, 0, attrs={"resolved": Ty("usize")})
            elif callee.value in ALLOCATOR_NAMES:
                callee.value = node.attrs["callee"] = ALLOCATOR_NAMES[callee.value]
                del node.children[1]
    return replace(ir, functions=functions)


def _makes_authority(node):
    return (isinstance(node, Node) and node.kind == "bind" and bool(node.children) and node.children[0].kind == "call"
            and node.children[0].children[0].value in _MAKING)
