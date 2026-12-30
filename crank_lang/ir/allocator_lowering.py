"""Give each allocating builtin the operation of its provider.

Source names an allocator in every call: buffer(T, mut heap, n). With a local of
type SystemAllocator the provider is known here, so the call becomes the heap
operation, buffer(T, n), and a handle that nothing else reads is left out: naming
the system heap costs nothing. Any other allocator becomes the first argument of
the allocator operation, allocator_buffer(mut a, T, n), and an Arena that of its
direct one where the IR has it (ARENA_FORMS). The checker names the
functions that have such a call, so the others are not read again.
"""
from dataclasses import replace

from crank_lang.frontend.error_handlers import nodes_of
from crank_lang.frontend.frontend import ALLOCATOR_FORMS, ALLOCATOR_NAMES, ALLOCATOR_POSITIONS, ARENA_FORMS, Node, Ty, clone_ast


# The calls that name an allocator in the source and can lose it here.
_NAMING = {*ALLOCATOR_FORMS, "arena"}


def _heap_handle(node):
    return (node.kind == "bind" and node.children and node.children[0].kind == "call"
            and node.children[0].children[0].value == "system_allocator")


def lower_allocators(ir, allocating):
    for name, function in ir.functions.items():
        if name not in allocating: continue
        released, reads = set(), set()
        handles, scopes = [], []
        # nodes_of yields the parent before queuing its children. Rewrite
        # each call here so removed heap operands never enter the walk.
        # Every surviving read counts, even before a release or in a field.
        for node in nodes_of(function):
            if node.kind == "name":
                reads.add(node.value)
                continue
            if node.kind != "call":
                if node.kind not in _WITHOUT_STATEMENTS:
                    scopes.append(node)
                    if node.kind == "bind" and _heap_handle(node): handles.append(node)
                continue
            if node.children[0].value not in _NAMING: continue
            callee = node.children[0]
            at = ALLOCATOR_POSITIONS.get(callee.value, 0) + 1
            provider = node.children[at].attrs.get("allocator_provider_type") if at < len(node.children) else None
            if provider is None: continue  # lowered before, when its function was first compiled
            allocator = node.children.pop(at)
            if provider.name == "SystemAllocator":
                released.add(allocator.children[0].value)
            else:
                direct = ARENA_FORMS.get(callee.value) if provider.name == "Arena" else None
                callee.value = node.attrs["callee"] = direct or ALLOCATOR_FORMS[callee.value]
                node.children.insert(1, allocator)
        if not released or not handles: continue
        unused = {id(node) for node in handles if node.value in released and node.value not in reads}
        if not unused: continue
        for node in scopes:
            for body in (node.children, *(part for part in node.attrs.values() if type(part) is list)):
                if any(id(statement) in unused for statement in body):
                    body[:] = [statement for statement in body if id(statement) not in unused]


BORROWED = {"Allocator", "SystemAllocator"}
MAKING = {"system_allocator", "allocator_of"}


def system_heap_only(ir, holders):
    """ir with direct heap calls, for a program where every Allocator is the system heap.

    A library constructor takes its allocator as an argument. In a program that makes
    no arena and has no other provider that argument says nothing, so it becomes a
    zero, and the program needs neither the arena runtime nor block headers.
    holders names the functions that make or are lent the heap; only they change.
    """
    functions = dict(ir.functions)
    for name in holders:
        function = functions[name] = clone_ast(ir.functions[name])
        for parameter in function.attrs["params"]:
            if parameter.attrs["type"].name in BORROWED: parameter.attrs.update(type=Ty("usize"), mutable=False)
        for node in list(nodes_of(function)):
            # The operands of these are expressions, so most nodes have no statement list to search.
            if node.kind not in _WITHOUT_STATEMENTS:
                for body in (node.children, *[part for part in node.attrs.values() if type(part) is list]):
                    if any([_makes_authority(statement) for statement in body]):
                        body[:] = [statement for statement in body if not _makes_authority(statement)]
            if node.kind != "call": continue
            callee = node.children[0]
            node.attrs.pop("allocator_injections", None)
            if callee.value in ir.functions:
                for index, parameter in enumerate(ir.functions[callee.value].attrs["params"], 1):
                    if parameter.attrs["type"].name in BORROWED:
                        node.children[index] = Node("literal", node.children[index].token, 0, attrs={"resolved": Ty("usize")})
            elif callee.value in ALLOCATOR_NAMES or callee.value == "allocator_read_stdin":
                callee.value = node.attrs["callee"] = ALLOCATOR_NAMES.get(callee.value, "read_stdin")
                del node.children[1]
    return replace(ir, functions=functions)


_WITHOUT_STATEMENTS = frozenset({"literal", "name", "call", "member", "prefix", "index", "cast"})


def _makes_authority(node):
    return (isinstance(node, Node) and node.kind == "bind" and bool(node.children) and node.children[0].kind == "call"
            and node.children[0].children[0].value in MAKING)
