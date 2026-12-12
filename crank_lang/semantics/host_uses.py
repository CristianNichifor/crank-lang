"""Which outside facilities a function can reach, by name, and through which calls.

The names are those of rule 2 in docs/design/enforced-effects-design.md. Naming a
function counts as using it, so a plain fn value is charged where it is written
and a call through it adds nothing. Lowering turns ref fn and own fn calls into
direct ones, which count here too: nothing marks them as made through a parameter.
"""
from collections import deque

from crank_lang.frontend.frontend import Node, expression_children
from crank_lang.semantics.drop_calls import DropCalls

NAMES = ("files", "input", "output", "args", "env", "clock", "extern", "unsafe")
# Every intrinsic that reaches the host has exactly one name here.
HOST_FUNCTIONS = {
    "host_file_open": "files", "host_file_read": "files", "host_file_write": "files", "host_file_close": "files",
    "host_dir_open": "files", "host_dir_open_file": "files", "host_dir_list": "files", "allocator_read_file": "files",
    "read_stdin": "input", "host_stdin_read": "input", "allocator_read_stdin": "input",
    "print": "output", "write_stdout": "output", "write_stderr": "output",
    "os.args": "args", "os.env": "env", "__time_monotonic_ns": "clock",
    "native_allocator": "extern",
}


def _direct(function, ir, drops):
    """(name -> the first host function used here, the functions named here in source order)."""
    uses, named = {}, {}
    pending = list(reversed(function.children))
    while pending:
        node = pending.pop()
        if not isinstance(node, Node): continue
        target = None
        if node.kind == "unsafe": uses.setdefault("unsafe", "unsafe")
        elif node.kind == "function_ref": target = node.value
        elif node.kind == "call" and not node.attrs.get("indirect"): target = ir.call_parts(node)[0]
        if target in ir.functions: named[target] = None
        elif target in ir.foreign_functions: uses.setdefault("extern", target)
        elif target in HOST_FUNCTIONS: uses.setdefault(HOST_FUNCTIONS[target], target)
        nested = [*expression_children(node)]
        for key in ("body", "else", "arms"): nested.extend(node.attrs.get(key, ()))
        pending.extend(reversed(nested))
    named.update(dict.fromkeys(drops.of_function(function)))
    return uses, named


def compute_host_uses(ir):
    """Function -> name -> a shortest call chain from that function to the host function."""
    drops = DropCalls(ir)
    direct, callers = {}, {name: [] for name in ir.functions}
    for name in sorted(ir.functions):
        direct[name], named = _direct(ir.functions[name], ir, drops)
        for target in named: callers[target].append(name)
    result = {name: {} for name in sorted(ir.functions)}
    for use in NAMES:
        # Breadth first from the functions that use the host directly, so each chain is a shortest one.
        following = {name: None for name in direct if use in direct[name]}
        pending = deque(following)
        while pending:
            target = pending.popleft()
            for caller in callers[target]:
                if caller not in following: following[caller] = target; pending.append(caller)
        for name in following:
            chain = [name]
            while following[chain[-1]] is not None: chain.append(following[chain[-1]])
            result[name][use] = [*chain, direct[chain[-1]][use]]
    return result
