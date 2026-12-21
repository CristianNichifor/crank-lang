"""Checked groups for opt-in parallel file I/O. Live files still need a runtime guard."""

from crank_lang.frontend.frontend import TASK_EXECUTOR, TIME_CLOCK, core_module_path
from crank_lang.frontend.traits import source_name
from crank_lang.integer_types import LANGUAGE_INTEGERS
from crank_lang.semantics.task_file_candidates import (
    _file_scope, _implicit_join, _parallel_executor, _read_spawn,
    mut_name_binding, native_file_parameter, placed_file_groups,
)
from crank_lang.semantics.task_file_writes import _literal_bytes, _write_input, _write_spawn


MAX_IO_GROUP = 32
_COMPUTE_SCALARS = LANGUAGE_INTEGERS | {"bool"}
_NETWORK_SINGLE = {"net.read", "net.write", "net.read_half", "net.write_half"}
_NETWORK = _NETWORK_SINGLE | {"net.read_exact", "net.write_all",
            "net.read_exact_interruptible", "net.write_all_interruptible"}
_RIGHTS = {"read": 1, "read_at": 1, "write": 2, "sync": 2}


def io_operation(spawn, ir):
    """Bundled operation name for reports and rights checks. No eligibility implied."""
    if spawn.kind != "bind" or len(spawn.children) != 1: return None
    call = spawn.children[0]
    if call.kind != "call" or "indirect" in call.attrs or not call.attrs.get("task_spawn"): return None
    target, _ = ir.call_parts(call)
    fn = ir.functions.get(target)
    if fn is None: return None
    name = source_name(fn.value)
    module = core_module_path(fn.token)
    if module == "net" and f"net.{name}" in _NETWORK: return f"net.{name}"
    if module == "fs" and name in _RIGHTS: return name
    return "compute" if spawn.attrs.get("task_parallel") else None


def io_right(spawn, ir):
    operation = io_operation(spawn, ir)
    if operation not in _RIGHTS: raise ValueError("expected a direct file task")
    return _RIGHTS[operation]


def _network_spawn(spawn, ir, operation):
    call = spawn.children[0]
    _, args = ir.call_parts(call)
    metadata = call.attrs["task_spawn"]
    if ("task_parallel" in spawn.attrs
            or len(metadata) != 2 or metadata[0] != spawn.value or type(metadata[1]) is not int):
        return None
    interruptible = operation.endswith("_interruptible")
    arity = 5 if interruptible else 2 if operation in _NETWORK_SINGLE else 3
    if len(args) != arity: return None
    writes = operation.startswith("net.write")
    payload = args[:3] if interruptible else args
    mutable = payload[:1] + payload[2:] if writes else payload
    bindings = [mut_name_binding(arg) for arg in mutable]
    if None in bindings or len(set(bindings)) != len(bindings): return None
    exclusive = set(bindings)
    for binding in bindings:
        info = ir.binding_info.get(binding)
        if info is None: return None
        exclusive.update(info.get("origins") or ())
    shared = set()
    if interruptible:
        signal = _capture_roots(args[3], ir, "ref")
        clock = args[4]
        if signal is None or clock.attrs.get("resolved") != TIME_CLOCK: return None
        clock_roots = _capture_roots(clock, ir)
        if clock_roots is None: return None
        shared.update(signal)
    if writes and not _literal_bytes(args[1], ir):
        data_roots = _write_input(args[1], ir)
        if data_roots is None: return None
        shared.update(data_roots)
    held = set(call.attrs.get("task_holds") or ())
    if (held != exclusive | shared or not held <= ir.binding_info.keys()
            or ir.binding_info.get(spawn.attrs.get("binding"), {}).get("origins") != held):
        return None
    if interruptible:
        shared.update(clock_roots)
    if writes and args[1].kind == "name":
        shared.add(args[1].attrs["binding"])
    return metadata[1], exclusive, shared


def _captured_executor(node, ir):
    return (node.kind == "bind" and not node.attrs.get("task_wait")
            and node.attrs.get("resolved") == TASK_EXECUTOR and len(node.children) == 1
            and node.children[0].kind == "name"
            and ir.binding_info.get(node.children[0].attrs.get("binding"), {}).get("type") == TASK_EXECUTOR)


def _capture_roots(argument, ir, mode=None):
    if mode is not None:
        if argument.kind == "deref" and argument.attrs.get("borrowed_projection"):
            argument = argument.children[0]
        if argument.kind != "prefix" or argument.value != mode: return None
        argument = argument.children[0]
    elif argument.kind == "literal":
        return set()
    if argument.kind != "name": return None
    binding = argument.attrs.get("binding")
    info = ir.binding_info.get(binding)
    if info is None: return None
    roots = {binding} | set(info.get("origins") or ())
    return roots if roots <= ir.binding_info.keys() else None


def _compute_spawn(spawn, ir, executor):
    if spawn.attrs.get("task_parallel") != executor.value: return None
    call = spawn.children[0]
    target, args = ir.call_parts(call)
    params = ir.functions[target].attrs["params"]
    if len(params) != len(args): return None
    shared = set()
    for arg, param in zip(args, params, strict=True):
        if param.attrs["mutable"]: return None
        mode = "ref" if param.attrs.get("readonly") else None
        ty = param.attrs["type"]
        if mode is None and (ty.name not in _COMPUTE_SCALARS or ty.elem is not None): return None
        roots = _capture_roots(arg, ir, mode)
        if roots is None: return None
        shared.update(roots)
    held = set(call.attrs.get("task_holds") or ())
    handle = ir.binding_info.get(spawn.attrs.get("binding"))
    if handle is None or not held <= shared or set(handle.get("origins") or ()) != held:
        return None
    return call.attrs["task_spawn"][1], set(), shared


def io_group(scope, ir, *, windows_files=False):
    """Select a complete group with independent exclusive and shared roots."""
    if not _file_scope(scope) or scope.attrs.get("latched"): return None
    body = scope.attrs.get("body", ())
    if not body: return None
    executor = body[0]
    group_end = next((i for i, node in enumerate(body[1:], 1) if io_operation(node, ir) is None), len(body))
    group = tuple(body[:group_end])
    count = len(group) - 1
    if not 2 <= count <= MAX_IO_GROUP: return None
    operations = [io_operation(spawn, ir) for spawn in group[1:]]
    network_count = sum(operation in _NETWORK for operation in operations)
    if network_count:
        if not scope.attrs.get("task_join_all"): return None
        if not (_parallel_executor(executor, ir) or _captured_executor(executor, ir)): return None
        # A wait before an admitted spawn may mention pending compute tasks
        # from this prefix. All other waits remain source-order boundaries.
        pending = set()
        for spawn in group[1:]:
            if set(spawn.attrs.get("task_wait", ())) - pending: return None
            if spawn.attrs.get("task_parallel"): pending.add(spawn.value)
        if any(node.kind == "bind" and node.children and node.children[0].attrs.get("task_spawn")
               for node in body[group_end:]): return None
    else:
        if not _parallel_executor(executor, ir) or len(body) != 2 * count + 1: return None
        if any(not _implicit_join(join, spawn.attrs.get("binding"))
               for spawn, join in zip(group[1:], body[group_end:])): return None

    local = {node.attrs.get("binding") for node in group}
    if None in local or len(local) != len(group): return None
    exclusive, shared = set(), set()
    previous = None
    for spawn, operation in zip(group[1:], operations, strict=True):
        if operation in _NETWORK:
            access = _network_spawn(spawn, ir, operation)
        elif operation == "compute":
            if not network_count: return None
            access = _compute_spawn(spawn, ir, executor)
        elif _RIGHTS[operation] == 1:
            access = _read_spawn(spawn, ir)
            target, _ = ir.call_parts(spawn.children[0])
            if not native_file_parameter(ir.functions[target].attrs["params"][0], ir): return None
        else:
            access = _write_spawn(spawn, ir, extended=True)
        if access is None: return None
        number, loans, inputs = access
        if (previous is not None and number != previous + 1
                or local & (loans | inputs) or loans & (exclusive | shared | inputs)
                or inputs & exclusive): return None
        previous = number
        exclusive.update(loans)
        shared.update(inputs)
    return group


def native_io_groups(body, ir, *, windows_files=False):
    return placed_file_groups(body, lambda scope: io_group(scope, ir, windows_files=windows_files))
