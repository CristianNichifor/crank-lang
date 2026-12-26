"""Checked groups for opt-in parallel file I/O. Live files still need a runtime guard."""

from dataclasses import replace

from crank_lang.frontend.frontend import TASK_CANCEL, TASK_EXECUTOR, TIME_CLOCK, TIME_DURATION, TIME_INSTANT, core_module_path
from crank_lang.frontend.traits import source_name
from crank_lang.integer_types import LANGUAGE_INTEGERS
from crank_lang.semantics.task_file_candidates import (
    _file_scope, _implicit_join, _parallel_executor, _read_spawn,
    mut_name_binding, native_file_parameter, placed_io_groups,
)
from crank_lang.semantics.task_file_writes import _literal_bytes, _write_input, _write_spawn


MAX_IO_GROUP = 32
_COMPUTE_SCALARS = LANGUAGE_INTEGERS | {"bool"}
_NETWORK_HALF_READS = {"net.read_half", "net.read_exact_half_cancellable", "net.read_exact_half_interruptible"}
_NETWORK_HALF_WRITES = {"net.write_half", "net.write_all_half_cancellable", "net.write_all_half_interruptible"}
_NETWORK_SINGLE = {"net.read", "net.write", "net.read_half", "net.write_half"}
_NETWORK = _NETWORK_HALF_READS | _NETWORK_HALF_WRITES | _NETWORK_SINGLE | {
    "net.read_exact", "net.write_all", "net.read_exact_interruptible", "net.write_all_interruptible",
}
_WORKER_NETWORK = _NETWORK | {"net.read_exact_cancellable", "net.write_all_cancellable"}
NETWORK_GRANT_STEPS = {"net.try_read_grant", "net.try_write_grant"}
_NETWORK_GRANT_WAIT = "net.wait_grants_interruptible"
_GRANT_SINGLE = {"net.read_grant_suspending", "net.write_grant_suspending"}
NETWORK_GRANT_SUSPENDING = _GRANT_SINGLE | {"net.read_exact_grant_suspending", "net.write_all_grant_suspending"}
_NETWORK_GRANT_OPERATIONS = NETWORK_GRANT_STEPS | NETWORK_GRANT_SUSPENDING | {_NETWORK_GRANT_WAIT}
_USER_HALVES = {"net.user_read_half", "net.user_write_half"}
_USER_PIPE = _USER_HALVES | {"net.user_pipe"}
_USER_GRANT = "net.user_grant"
_USER_IO = _USER_PIPE | {_USER_GRANT, "user_file"}
_METADATA = {"size", "kind"}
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
    if module == "net" and f"net.{name}" in _NETWORK | _NETWORK_GRANT_OPERATIONS: return f"net.{name}"
    if module == "fs" and name in _RIGHTS: return name
    return "compute" if spawn.attrs.get("task_parallel") else None


def _forwards_argument(arg, param):
    # Lowered readonly arguments may have an implicit dereference around ref.
    prefix = "mut" if param.attrs["mutable"] else "ref" if param.attrs.get("readonly") else None
    if prefix == "ref" and arg.kind == "deref" and arg.attrs.get("borrowed_projection"):
        arg = arg.children[0]
    if prefix:
        if arg.kind != "prefix" or arg.value != prefix: return False
        arg = arg.children[0]
    binding = param.attrs.get("binding")
    return binding is not None and arg.kind == "name" and arg.attrs.get("binding") == binding


def _user_operation(spawn, ir):
    from crank_lang.semantics.task_io_functions import user_io_spawn
    access = user_io_spawn(spawn, ir)
    return access[0] if access else None


def native_io_operation(spawn, ir):
    return _forwarded_operation(spawn, ir) or _user_operation(spawn, ir)


def _forwarded_operation(spawn, ir):
    """Retry only transparent forwarding chains. No prefix or cleanup can run twice."""
    direct = io_operation(spawn, ir)
    if direct is not None or spawn.kind != "bind" or len(spawn.children) != 1: return direct
    call = spawn.children[0]
    if call.kind != "call" or "indirect" in call.attrs or not call.attrs.get("task_spawn"): return None
    target, _ = ir.call_parts(call)
    seen = set()
    while target not in seen:
        seen.add(target)
        fn = ir.functions.get(target)
        if fn is None: return None
        if core_module_path(fn.token) == "net":
            operation = "net." + source_name(fn.value)
            return operation if operation in _NETWORK_SINGLE | NETWORK_GRANT_SUSPENDING else None
        if len(fn.children) != 1 or fn.attrs.get("using"): return None
        result = fn.children[0]
        if result.kind != "return" or len(result.children) != 1: return None
        call = result.children[0]
        if call.kind != "call" or "indirect" in call.attrs: return None
        target, args = ir.call_parts(call)
        callee = ir.functions.get(target)
        if callee is None or callee.attrs["return"] != fn.attrs["return"]: return None
        params, forwarded = fn.attrs["params"], callee.attrs["params"]
        if len(params) != len(args) or len(params) != len(forwarded): return None
        for param, other, arg in zip(params, forwarded, args, strict=True):
            if any(param.attrs.get(key) != other.attrs.get(key)
                   for key in ("type", "mutable", "readonly", "comptime")): return None
            if not _forwards_argument(arg, param): return None
    return None


def io_right(spawn, ir):
    operation = io_operation(spawn, ir)
    if operation is None:
        from crank_lang.semantics.task_io_functions import user_file_right
        if _user_operation(spawn, ir) == "user_file":
            return user_file_right(spawn, ir)
    if operation not in _RIGHTS: raise ValueError("expected a direct file task")
    return _RIGHTS[operation]


def _network_spawn(spawn, ir, operation):
    call = spawn.children[0]
    _, args = ir.call_parts(call)
    metadata = call.attrs["task_spawn"]
    if ("task_parallel" in spawn.attrs
            or len(metadata) != 2 or metadata[0] != spawn.value or type(metadata[1]) is not int):
        return None
    suspending = operation in NETWORK_GRANT_SUSPENDING
    interruptible = operation.endswith("_interruptible") or suspending
    cancellable = operation.endswith("_cancellable")
    payload_count = 2 if operation in _NETWORK_SINGLE | NETWORK_GRANT_STEPS | _GRANT_SINGLE else 3
    control_count = 3 if suspending else 2 if interruptible else int(cancellable)
    if len(args) != payload_count + control_count: return None
    writes = operation.startswith("net.write") or operation == "net.try_write_grant"
    payload = args[:payload_count]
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
        signal = _capture_roots(args[payload_count], ir, "ref")
        clock = args[payload_count + 1]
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
    if suspending:
        deadline = _capture_roots(args[-1], ir)
        if deadline is None or args[-1].attrs.get("resolved") != TIME_INSTANT: return None
        shared.update(deadline)
    if cancellable:
        cancel = _cancel_capture(args[3], ir)
        if cancel is None: return None
        shared.update(cancel)
    if writes and args[1].kind == "name":
        shared.add(args[1].attrs["binding"])
    return metadata[1], exclusive, shared


def _network_grant_wait_spawn(spawn, ir):
    call = spawn.children[0]
    _, args = ir.call_parts(call)
    metadata = call.attrs["task_spawn"]
    if ("task_parallel" in spawn.attrs or len(args) != 5
            or len(metadata) != 2 or metadata[0] != spawn.value or type(metadata[1]) is not int):
        return None
    grants = _capture_roots(args[0], ir, "mut")
    interests = _capture_roots(args[1], ir)
    signal = _capture_roots(args[2], ir, "ref")
    clock = _capture_roots(args[3], ir)
    span = _capture_roots(args[4], ir)
    if (None in (grants, interests, signal, clock, span)
            or args[3].attrs.get("resolved") != TIME_CLOCK or args[4].attrs.get("resolved") != TIME_DURATION):
        return None
    held = set(call.attrs.get("task_holds") or ())
    handle = ir.binding_info.get(spawn.attrs.get("binding"))
    if handle is None or held != grants | signal or set(handle.get("origins") or ()) != held:
        return None
    return metadata[1], grants, interests | signal | clock | span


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


def _compute_spawn(spawn, ir, executor, *, worker=False):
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


_STREAMS = {"read": ("stream.read", 2), "write_stream": ("stream.write", 2),
            "read_cancellable": ("stream.read", 3), "write_stream_cancellable": ("stream.write", 3)}
_STREAM_OPERATIONS = frozenset(operation for operation, _ in _STREAMS.values())

_CANCELLABLE = {"read_cancellable": ("read", 3), "read_at_cancellable": ("read_at", 4),
                "write_cancellable": ("write", 3)}


def _deadline_operand(spawn, ir):
    """Expose the underlying call for analysis only. Emit the real gate."""
    if spawn.kind != "bind" or len(spawn.children) != 1: return None
    call = spawn.children[0]
    if call.kind != "call" or "indirect" in call.attrs or not call.attrs.get("task_spawn"): return None
    gate, args = ir.call_parts(call)
    wrapper = ir.functions.get(gate)
    target = wrapper.attrs.get("task_deadline_target") if wrapper else None
    if target not in ir.functions or gate != "__task_spawn_deadline_" + target or not args: return None
    inner = ir.functions[target]
    result = inner.attrs["return"]
    name = replace(call.children[0], value=target)
    direct = replace(call, children=[name, *args[1:]], attrs={**call.attrs, "callee": target, "resolved": result})
    return replace(spawn, children=[direct], attrs={**spawn.attrs, "resolved": result})


def worker_io_site(spawn, ir):
    """The normalized worker operation and its FileAccess argument index."""
    if (operand := _deadline_operand(spawn, ir)) is not None:
        site = worker_io_site(operand, ir)
        if site is None: return None
        operation, index = site
        return operation, None if index is None else index + 1
    operation = io_operation(spawn, ir)
    if operation in _RIGHTS:
        return operation, 0
    if operation == "compute" or operation in _NETWORK | _NETWORK_GRANT_OPERATIONS: return operation, None
    if spawn.kind != "bind" or len(spawn.children) != 1: return None
    call = spawn.children[0]
    if call.kind != "call" or "indirect" in call.attrs or not call.attrs.get("task_spawn"): return None
    target, args = ir.call_parts(call)
    fn = ir.functions.get(target)
    if fn is None: return None
    module = core_module_path(fn.token)
    if module == "net":
        operation = f"net.{source_name(fn.value)}"
        return (operation, None) if operation in _WORKER_NETWORK else None
    if module == "io" and (stream := _STREAMS.get(source_name(fn.value))) and len(args) == stream[1]:
        return stream[0], None
    if module != "fs":
        user = _user_operation(spawn, ir)
        if user == "user_file":
            from crank_lang.semantics.task_io_functions import user_file_index
            return user, user_file_index(spawn, ir)
        return (user, None) if user else None
    name = source_name(fn.value)
    if name in _METADATA and len(args) == 1: return name, 0
    cancellable = _CANCELLABLE.get(name)
    if cancellable is None or len(args) != cancellable[1]: return None
    return cancellable[0], 0


def _cancel_capture(argument, ir):
    if argument.attrs.get("resolved") != TASK_CANCEL: return None
    if argument.kind == "call" and "indirect" not in argument.attrs:
        target, args = ir.call_parts(argument)
        fn = ir.functions.get(target)
        if target == "__task_never_cancelled" and not args and fn and fn.attrs.get("compiler_helper"):
            return set()
    return _capture_roots(argument, ir)


def _cancellable_spawn(spawn, ir, operation):
    call = spawn.children[0]
    target, args = ir.call_parts(call)
    fn = ir.functions[target]
    params = fn.attrs["params"]
    metadata = call.attrs["task_spawn"]
    if (spawn.attrs.get("task_wait") or "task_parallel" in spawn.attrs
            or len(metadata) != 2 or metadata[0] != spawn.value or type(metadata[1]) is not int
            or fn.attrs.get("using") or len(params) != len(args)
            or not params[0].attrs["mutable"] or not native_file_parameter(params[0], ir)
            or params[-1].attrs["type"] != TASK_CANCEL):
        return None
    token = _cancel_capture(args[-1], ir)
    if token is None: return None
    file = mut_name_binding(args[0])
    if file not in ir.binding_info: return None
    held = set(call.attrs.get("task_holds") or ())
    if (not held <= ir.binding_info.keys()
            or ir.binding_info.get(spawn.attrs.get("binding"), {}).get("origins") != held):
        return None
    if operation != "write":
        from crank_lang.semantics.task_file_candidates import read_position
        into = mut_name_binding(args[1])
        position = read_position(args[:-1], ir)
        if into == file or not {file, into} <= held or position is None: return None
        return metadata[1], held, position | token

    shared = set() if _literal_bytes(args[1], ir) else _write_input(args[1], ir)
    if shared is None or file in shared or held != {file} | shared: return None
    if args[1].kind == "name": shared.add(args[1].attrs["binding"])
    return metadata[1], {file}, shared | token


def _stream_spawn(spawn, ir, operation):
    call = spawn.children[0]
    target, args = ir.call_parts(call)
    params = ir.functions[target].attrs["params"]
    metadata = call.attrs["task_spawn"]
    if ("task_parallel" in spawn.attrs
            or len(metadata) != 2 or metadata[0] != spawn.value or type(metadata[1]) is not int
            or not params[0].attrs["readonly"]):
        return None
    stream = _capture_roots(args[0], ir)
    if stream is None: stream = _capture_roots(args[0], ir, "ref")
    token = set()
    if len(args) == 3:
        token = _cancel_capture(args[-1], ir)
    if stream is None or token is None: return None
    exclusive = set()
    shared = set(stream)
    if operation == "stream.read":
        binding = mut_name_binding(args[1])
        if binding not in ir.binding_info: return None
        exclusive = {binding} | set(ir.binding_info[binding].get("origins") or ())
    elif not _literal_bytes(args[1], ir):
        data = _write_input(args[1], ir)
        if data is None: return None
        shared.update(data)
    held = set(call.attrs.get("task_holds") or ())
    if (not exclusive <= held or not held <= exclusive | shared
            or not held <= ir.binding_info.keys()
            or ir.binding_info.get(spawn.attrs.get("binding"), {}).get("origins") != held):
        return None
    if operation == "stream.write" and args[1].kind == "name":
        shared.add(args[1].attrs["binding"])
    return metadata[1], exclusive, shared | token


def _metadata_spawn(spawn, ir):
    call = spawn.children[0]
    target, args = ir.call_parts(call)
    params = ir.functions[target].attrs["params"]
    metadata = call.attrs["task_spawn"]
    if (spawn.attrs.get("task_wait") or "task_parallel" in spawn.attrs
            or len(metadata) != 2 or metadata[0] != spawn.value or type(metadata[1]) is not int
            or not params[0].attrs["readonly"] or not native_file_parameter(params[0], ir)):
        return None
    roots = _capture_roots(args[0], ir, "ref")
    if roots is None: roots = _capture_roots(args[0], ir)
    if roots is None: return None
    held = set(call.attrs.get("task_holds") or ())
    if not held <= roots or ir.binding_info.get(spawn.attrs.get("binding"), {}).get("origins") != held:
        return None
    return metadata[1], set(), roots


def io_group(scope, ir, *, windows_files=False, worker_cancellation=False,
             worker_streams=False, worker_metadata=False, native=False):
    """Select a complete group with independent exclusive and shared roots."""
    if not _file_scope(scope) or scope.attrs.get("latched"): return None
    body = scope.attrs.get("body", ())
    if not body: return None
    executor = body[0]
    def operation_of(node):
        operation = native_io_operation(node, ir) if native else io_operation(node, ir)
        if operation is None and (worker_cancellation or worker_streams or worker_metadata) and (site := worker_io_site(node, ir)):
            if site[0] in _STREAM_OPERATIONS:
                if worker_streams: return site[0]
            elif site[0] in _METADATA:
                if worker_metadata: return site[0]
            elif worker_cancellation:
                return site[0]
        return operation

    group_end = next((i for i, node in enumerate(body[1:], 1) if operation_of(node) is None), len(body))
    group = tuple(body[:group_end])
    count = len(group) - 1
    if not 2 <= count <= MAX_IO_GROUP: return None
    operations = [operation_of(spawn) for spawn in group[1:]]
    network_ops = [operation for operation in operations if operation in _WORKER_NETWORK | _USER_PIPE]
    network_count = len(network_ops)
    # The native ABI has one claimed connection. Only its split grants can
    # supply two independent blocking directions.
    if network_count > 1:
        directions = set(network_ops)
        if network_count != 2 or not (directions & (_NETWORK_HALF_READS | {"net.user_read_half"})
                                       and directions & (_NETWORK_HALF_WRITES | {"net.user_write_half"})):
            return None
    grant_ops = [operation for operation in operations if operation in _NETWORK_GRANT_OPERATIONS | {_USER_GRANT}]
    if grant_ops and (network_count or grant_ops.count(_NETWORK_GRANT_WAIT) > 1):
        return None
    if not native and _USER_GRANT not in operations and any(operation in NETWORK_GRANT_SUSPENDING for operation in operations):
        # The round dispatcher must finish every runnable task before polling.
        # Only suspended grant frames and finite sibling work may enter it.
        allowed = NETWORK_GRANT_SUSPENDING | NETWORK_GRANT_STEPS | {"compute"}
        # Node can finish a regular file read in one turn. The native
        # dispatcher does not admit synchronous calls in its rounds.
        if worker_metadata:
            allowed |= {"read", "read_at", "user_file"}
        if any(operation not in allowed for operation in operations): return None
    stream_count = sum(operation in _STREAM_OPERATIONS for operation in operations)
    if stream_count > 1 or stream_count and network_count: return None
    file_compute = ("compute" in operations and
                    any(op in _RIGHTS or op == "user_file" for op in operations))
    if network_count or stream_count or grant_ops or file_compute or "user_file" in operations:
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
        if operation in _USER_IO:
            from crank_lang.semantics.task_io_functions import user_io_spawn
            user = user_io_spawn(spawn, ir)
            if not user or user[0] != operation: return None
            access = user[1:]
        elif operation == _NETWORK_GRANT_WAIT:
            access = _network_grant_wait_spawn(spawn, ir)
        elif operation in _WORKER_NETWORK | NETWORK_GRANT_STEPS | NETWORK_GRANT_SUSPENDING:
            access = _network_spawn(spawn, ir, operation)
        elif operation in _STREAM_OPERATIONS:
            access = _stream_spawn(spawn, ir, operation)
        elif operation == "compute":
            if not (network_count or stream_count or grant_ops or file_compute): return None
            access = _compute_spawn(spawn, ir, executor, worker=bool(stream_count))
        elif operation in _METADATA:
            access = _metadata_spawn(spawn, ir)
        elif worker_cancellation and io_operation(spawn, ir) is None:
            access = _cancellable_spawn(spawn, ir, operation)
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


def native_fiber_wait(operations):
    """Select a readiness domain when re-entering the spawn could repeat work."""
    ops = set(operations)
    if ops & (_USER_PIPE | (_WORKER_NETWORK - _NETWORK_SINGLE)):
        return "uni_net_pipe_wait"
    if ops & {_USER_GRANT, _NETWORK_GRANT_WAIT} or (ops & NETWORK_GRANT_SUSPENDING and
                              ops - NETWORK_GRANT_SUSPENDING - NETWORK_GRANT_STEPS - {"compute"}):
        return "uni_net_grant_wait"
    return None


def native_pipe_steps(operations):
    """The ordinary relay may retry single calls, never an exact transfer's prefix."""
    network = {op for op in operations if op.startswith("net.")}
    return network if network <= _NETWORK_SINGLE else set()


def native_io_groups(body, ir, *, windows_files=False):
    return placed_io_groups(body, lambda scope: io_group(scope, ir, windows_files=windows_files, native=True))



def _worker_deadline_group(scope, ir, *, streams):
    """Validate a full deadline scope while leaving all clock and token refreshes in place."""
    if not _file_scope(scope) or not scope.attrs.get("task_worker_deadline") or scope.attrs.get("latched"):
        return None
    body = scope.attrs.get("body", ())
    if not body or not _parallel_executor(body[0], ir): return None
    executor, *remaining = body
    start = next((i for i, node in enumerate(remaining)
                  if not (node.attrs.get("task_deadline_setup") or node.attrs.get("task_cancel_token"))), len(remaining))
    setup = remaining[:start]
    if not any(node.attrs.get("task_deadline_setup") for node in setup): return None
    if any(node.attrs.get("task_wait") for node in setup): return None
    tokens = {node.attrs["binding"] for node in setup if node.attrs.get("task_cancel_token")}
    spawns, operands = [], []
    refreshed = False
    tail = remaining[start:]
    for index, node in enumerate(tail):
        if node.attrs.get("task_deadline_refresh"):
            if node.attrs.get("task_wait"): return None
            refreshed = True
            continue
        operand = _deadline_operand(node, ir) if refreshed else None
        if operand is None: break
        if io_operation(operand, ir) != "compute":
            # A delayed launch can cross the deadline after the gate flag
            # was captured. Require a live same-scope token in every I/O call.
            target, args = ir.call_parts(operand.children[0])
            fn = ir.functions[target]
            name = source_name(fn.value)
            cancellable = (core_module_path(fn.token) == "fs" and name in _CANCELLABLE
                           or core_module_path(fn.token) == "io" and
                           name in _STREAMS and _STREAMS[name][1] == 3)
            if not cancellable or args[-1].attrs.get("binding") not in tokens: return None
        spawns.append(node)
        operands.append(operand)
        refreshed = False
    else:
        return None
    count = len(spawns)
    joins = tail[index:]
    if refreshed or not 2 <= count <= MAX_IO_GROUP or len(joins) != count: return None
    handles = {spawn.value for spawn in spawns}
    implicit = []
    for join, spawn in zip(joins, spawns, strict=True):
        if set(join.attrs.get("task_wait", ())) - handles: return None
        attrs = {key: value for key, value in join.attrs.items() if key != "task_wait"}
        join = replace(join, attrs=attrs)
        if not _implicit_join(join, spawn.attrs.get("binding")): return None
        implicit.append(join)
    checked = replace(scope, attrs={**scope.attrs, "body": [executor, *operands, *implicit],
                                    "task_join_all": True})
    group = io_group(checked, ir, worker_cancellation=True, worker_streams=streams, worker_metadata=True)
    return (executor, *spawns) if group is not None else None


def validate_worker_network(ir, live, mode):
    """Check the guest claim before the launcher contacts a peer."""
    claims = {"take": "preconnected", "dial": "request", "accept_once": "request", "batch": "batch",
              "take_grants": "slots", "take_grants_and_stderr": "slots"}
    if mode is True:
        mode = "preconnected"
    for name in live:
        fn = ir.functions[name]
        if core_module_path(fn.token) == "net":
            expected = claims.get(source_name(fn.value))
            if expected and expected != mode:
                raise ValueError(f"Wasm worker net.{source_name(fn.value)} requires a {expected} grant")


def worker_grant_rounds(spawns, ir, workers):
    # Only these direct calls have a resumable ABI. The buffer, explicit
    # progress counter and deadline all survive in the original spawn frame.
    if len(spawns) <= workers + 1:
        return False
    # Only complete independent groups reach this point. Compute tasks
    # still pass the worker effect checks and, like regular file reads,
    # use one turn. Groups without sockets need no network import.
    operations = {worker_io_site(spawn, ir)[0] for spawn in spawns}
    allowed = NETWORK_GRANT_SUSPENDING | {"read", "read_at", "compute", "user_file"}
    return bool(operations & NETWORK_GRANT_SUSPENDING) and operations <= allowed


def require_worker_network_peers(group, ir, workers):
    if worker_grant_rounds(group[1:], ir, workers):
        return
    operations = [worker_io_site(spawn, ir)[0] for spawn in group[1:]]
    # Both I/O directions and any signal-producing task must be able to
    # run while the others wait. Do not leave an operation in a guest queue.
    peers = len(operations) - 1
    if any(operation in _NETWORK_GRANT_OPERATIONS | {_USER_GRANT} for operation in operations) and workers < peers:
        raise ValueError(f"independent grant group requires at least {peers} Wasm workers")
    if any(operation in _USER_PIPE for operation in operations) and workers < peers:
        raise ValueError(f"network task group requires at least {peers} Wasm workers")
    if sum(operation in _WORKER_NETWORK for operation in operations) == 2 and workers < peers:
        raise ValueError(f"split network task group requires at least {peers} Wasm workers")


def worker_io_groups(body, ir, *, cancellation=False, streams=False, network=False):
    """Select complete worker groups with independent loans and I/O."""
    def select(scope):
        if cancellation and scope.attrs.get("task_worker_deadline"):
            return _worker_deadline_group(scope, ir, streams=streams)
        return io_group(scope, ir, worker_cancellation=cancellation,
                        worker_streams=streams, worker_metadata=True)

    return {scope: group for scope, group in placed_io_groups(body, select).items()
            if all((site := worker_io_site(spawn, ir)) is not None
                   and (network or site[0] not in _WORKER_NETWORK | _USER_PIPE)
                   and (network == "slots" or site[0] not in _NETWORK_GRANT_OPERATIONS | {_USER_GRANT}) for spawn in group[1:])}


def worker_io_right(spawn, ir):
    operation = worker_io_site(spawn, ir)[0]
    if operation == "user_file": return io_right(spawn, ir)
    return 0 if operation in _METADATA else _RIGHTS[operation]
