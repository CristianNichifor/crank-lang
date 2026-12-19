"""Caller-thread cancellation for a single direct, implicitly joined read."""

from crank_lang.frontend.frontend import BOOL, TASK_CANCEL, TIME_CLOCK, Ty
from crank_lang.frontend.modules import builtin_module_name
from crank_lang.semantics.task_file_candidates import (
    _implicit_join, _parallel_executor, _read_spawn, bundled_read, mut_name_binding, read_parameters,
)


def _forwarded_call(statement, params, ir):
    """Match try f(mut file, mut into) with exactly the two incoming loans."""
    if len(statement.children) != 1: return None
    attempt = statement.children[0]
    if attempt.kind != "prefix" or attempt.value != "try" or len(attempt.children) != 1: return None
    call = attempt.children[0]
    if call.kind != "call" or "indirect" in call.attrs: return None
    name, args = ir.call_parts(call)
    if len(args) != 2 or len(params) != 2: return None
    if any(mut_name_binding(a) != p.attrs["binding"] for a, p in zip(args, params)): return None
    return ir.functions.get(name)


def _deadline_read(body, ir):
    """Recognize task_forms.cancel_after and its generated deadline gate.

    Ordinary fs.read returns fs.Error, so a deadline needs a forwarding
    function returning an error that also includes task.Error.
    """
    clock, limit, live, expired, refresh, spawn, _ = body
    for node, ty in ((clock, TIME_CLOCK), (limit, Ty("i64")), (live, TASK_CANCEL), (expired, BOOL)):
        if node.kind != "bind" or not node.attrs.get("task_follow_up") or node.attrs.get("resolved") != ty:
            return False
    if (refresh.kind != "assign" or not refresh.attrs.get("task_follow_up")
            or refresh.children[0].attrs.get("binding") != expired.attrs["binding"]
            or spawn.kind != "bind" or spawn.attrs.get("task_wait") or "task_parallel" in spawn.attrs):
        return False
    call = spawn.children[0]
    if call.kind != "call" or not call.attrs.get("task_spawn") or "indirect" in call.attrs: return False
    name, args = ir.call_parts(call)
    gate = ir.functions.get(name)
    if (gate is None or not name.startswith("__task_spawn_deadline_") or len(gate.children) != 3
            or len(args) != 3 or args[0].attrs.get("binding") != expired.attrs["binding"]):
        return False
    held = set(call.attrs.get("task_holds") or ())
    loans = {mut_name_binding(item) for item in args[1:]}
    if (None in loans or len(loans) != 2 or not loans <= held
            or ir.binding_info.get(spawn.attrs["binding"], {}).get("origins") != held):
        return False
    # Match the wrapper generated for exactly this target, never a user
    # function with a similar name or an additional side effect.
    if gate.children[1].kind != "bind": return False
    target = _forwarded_call(gate.children[1], gate.attrs["params"][1:], ir)
    if (target is None or name != "__task_spawn_deadline_" + target.value
            or len(target.children) != 1 or target.children[0].kind != "return"):
        return False
    params = read_parameters(target, 2, ir)
    if params is None: return False
    read = _forwarded_call(target.children[0], params, ir)
    return read is not None and bundled_read(read, 2) == "read"


def single_read(body, emitter):
    """Only intercept a plain fs.read when its join can propagate task.Error."""
    if len(body) not in (3, 7, 8) or emitter.memory_limit is not None or emitter.return_type.name != "error":
        return None
    ir = emitter.ir
    spawn, join = body[-2:]
    if not _implicit_join(join, spawn.attrs.get("binding")): return None
    # task.sequential() leaves no executor binding in the lowered scope.
    if len(body) == 7:
        if not emitter.file_read_deadlines: return None
    elif not _parallel_executor(body[0], ir):
        return None
    scope = None
    if len(body) >= 7:
        if not _deadline_read(body[-7:], ir): return None
        scope = body[-7].value, body[-6].value
    elif (emitter.file_read_deadlines or _read_spawn(spawn, ir) is None
          or len(ir.call_parts(spawn.children[0])[1]) != 2):
        return None
    # Look up the flattened tags in the actual return enum. Unrelated errors
    # with the same spelling must never be treated as cancellation.
    error = ir.records.get(emitter.return_type.size.name)
    if error is None or "error_code" in join.children[0].attrs: return None
    tags = {}
    for code, variant in enumerate(error.children, 1):
        if variant.value not in ("Cancelled", "DeadlineExceeded"): continue
        origin = ir.records.get(variant.attrs.get("origin", error.value))
        if origin is not None and builtin_module_name(origin.token.file) == "compiler.task":
            tags[variant.value] = code
    if len(tags) != 2: return None
    return spawn, join.children[0], tags["Cancelled"], tags["DeadlineExceeded"], scope


def emit_single_read(emitter, candidate):
    """Keep normal call, rights checks, result and cleanup. Override only a stopped join."""
    spawn, attempt, cancelled, deadline, scope = candidate
    previous = emitter.fresh("previous_slot")
    stop = emitter.fresh("read_stop")
    emitter.line(f"uni_u32 {stop} = 0;")
    emitter.line("#if UNI_TASK_FILE_CANCEL_ENABLED")
    if emitter.file_read_deadlines:
        clock, limit = (emitter.env[name] for name in scope)
        control = emitter.fresh("read_control")
        emitter.line(f"uni_task_file_control {control} = {{0}};")
        emitter.line(f"uni_task_file_slot {previous} = uni_task_file_deadline_enter(&{control}, {clock}, {limit});")
    else:
        emitter.line(f"uni_task_file_slot {previous} = uni_task_file_single_enter();")
    if scope and not emitter.file_read_deadlines:
        clock, limit = (emitter.env[name] for name in scope)
        emitter.line(f"uni_task_file_scope_deadline({clock}, {limit});")
    emitter.line("#endif")
    emitter.stmt(spawn)
    emitter.line("#if UNI_TASK_FILE_CANCEL_ENABLED")
    emitter.line(f"{stop} = uni_task_file_single_leave({previous}, {cancelled}u, {deadline}u);")
    emitter.line("#endif")
    emitter.env[("@read_stop", id(attempt))] = stop
