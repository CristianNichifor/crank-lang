"""Cancellation for an implicitly joined read or a deadline group."""

from dataclasses import dataclass

from crank_lang.frontend.frontend import BOOL, TASK_CANCEL, TIME_CLOCK, Ty
from crank_lang.frontend.modules import builtin_module_name
from crank_lang.semantics.task_file_candidates import (
    MAX_FILE_READS, _implicit_join, _parallel_executor, _read_spawn, bundled_read, mut_name_binding,
    native_file_parameter, read_parameters, read_position,
)


def _forwarded_call(statement, params, ir):
    """Forward both loans and, for read_at, the exact by-value position."""
    if len(statement.children) != 1: return None
    attempt = statement.children[0]
    if attempt.kind != "prefix" or attempt.value != "try" or len(attempt.children) != 1: return None
    call = attempt.children[0]
    if call.kind != "call" or "indirect" in call.attrs: return None
    name, args = ir.call_parts(call)
    if len(args) != len(params) or len(args) not in (2, 3): return None
    if len(args) == 3:
        if args[2].kind != "name" or args[2].attrs.get("binding") != params[2].attrs["binding"]: return None
    if any(mut_name_binding(a) != p.attrs["binding"] for a, p in zip(args[:2], params[:2])): return None
    return ir.functions.get(name)


def _deadline_read(header, refresh, spawn, ir, *, positioned=False):
    """Recognize task_forms.cancel_after and its generated deadline gate.

    A bundled read returns fs.Error, so a deadline needs a forwarding
    function returning an error that also includes task.Error.
    """
    clock, limit, live, expired = header
    for node, ty in ((clock, TIME_CLOCK), (limit, Ty("i64")), (live, TASK_CANCEL), (expired, BOOL)):
        if node.kind != "bind" or not node.attrs.get("task_follow_up") or node.attrs.get("resolved") != ty:
            return False
    if (refresh.kind != "assign" or not refresh.attrs.get("task_follow_up")
            or len(refresh.children) != 2 or refresh.children[0].attrs.get("binding") != expired.attrs["binding"]
            or spawn.kind != "bind" or len(spawn.children) != 1
            or spawn.attrs.get("task_wait") or "task_parallel" in spawn.attrs):
        return False
    call = spawn.children[0]
    if call.kind != "call" or not call.attrs.get("task_spawn") or "indirect" in call.attrs: return False
    name, args = ir.call_parts(call)
    gate = ir.functions.get(name)
    if (gate is None or not name.startswith("__task_spawn_deadline_") or len(gate.children) != 3
            or len(gate.attrs.get("params", ())) != len(args) or gate.attrs.get("using")
            or not (len(args) == 3 or positioned and len(args) == 4)
            or args[0].kind != "name" or args[0].attrs.get("binding") != expired.attrs["binding"]):
        return False
    held = set(call.attrs.get("task_holds") or ())
    loans = {mut_name_binding(item) for item in args[1:3]}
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
    arity = len(args) - 1
    params = read_parameters(target, arity, ir)
    if params is None: return False
    read = _forwarded_call(target.children[0], params, ir)
    return read is not None and bundled_read(read, arity) is not None


def single_read(body, emitter):
    """Only intercept reads whose implicit join can propagate task.Error."""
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
        if not _deadline_read(body[-7:-3], body[-3], spawn, ir, positioned=emitter.file_read_deadlines): return None
        # The adapter is active during argument evaluation. An offset must
        # never invoke another operation or evaluate a trapping expression.
        if read_position(ir.call_parts(spawn.children[0])[1][1:], ir) is None: return None
        scope = body[-7].value, body[-6].value
    elif (emitter.file_read_deadlines or _read_spawn(spawn, ir) is None
          or len(ir.call_parts(spawn.children[0])[1]) != 2):
        return None
    if "error_code" in join.children[0].attrs: return None
    tags = _stop_tags(emitter.return_type, ir)
    if tags is None: return None
    return spawn, join.children[0], *tags, scope


def _stop_tags(result, ir):
    # Look up the flattened tags in the actual return enum. Unrelated errors
    # with the same spelling must never be treated as cancellation.
    if not isinstance(result.size, Ty): return None
    error = ir.records.get(result.size.name)
    if error is None: return None
    tags = {}
    for code, variant in enumerate(error.children, 1):
        if variant.value not in ("Cancelled", "DeadlineExceeded"): continue
        origin = ir.records.get(variant.attrs.get("origin", error.value))
        if origin is not None and builtin_module_name(origin.token.file) == "compiler.task":
            tags[variant.value] = code
    if len(tags) != 2: return None
    return tags["Cancelled"], tags["DeadlineExceeded"]


@dataclass(frozen=True)
class DeadlineGroup:
    group: tuple
    clock: str
    limit: str
    tags: tuple


def _clock_refresh(refresh, header, ir):
    # Refreshes run after capturing previous frames. Never move an arbitrary
    # expression or a second use of a loan ahead of a read.
    check = refresh.children[1]
    if (refresh.value != "=" or check.kind != "binary" or check.value != ">=" or len(check.children) != 2
            or check.children[1].kind != "name" or check.children[1].attrs.get("binding") != header[1].attrs["binding"]):
        return False
    now = check.children[0]
    if now.kind != "call" or "indirect" in now.attrs: return False
    name, inputs = ir.call_parts(now)
    helper = ir.functions.get(name)
    return (name == "__time_now" and helper is not None and helper.attrs.get("compiler_helper")
            and len(inputs) == 1 and inputs[0].kind == "name"
            and inputs[0].attrs.get("binding") == header[0].attrs["binding"])


def _pure_deadline_gate(gate, deadline):
    """The two statements around the forwarding call must have no other effect."""
    guard, value, result = gate.children
    expired = gate.attrs["params"][0]
    if (expired.attrs.get("type") != BOOL or expired.attrs.get("mutable") or expired.attrs.get("readonly")
            or guard.kind != "if" or guard.attrs.get("else") or len(guard.children) != 1
            or guard.children[0].kind != "name" or guard.children[0].attrs.get("binding") != expired.attrs["binding"]
            or len(guard.attrs.get("body", ())) != 1 or result.kind != "return" or len(result.children) != 1
            or result.children[0].kind != "name" or result.children[0].attrs.get("binding") != value.attrs["binding"]):
        return False
    failure = guard.attrs["body"][0]
    if failure.kind != "return" or len(failure.children) != 1: return False
    call = failure.children[0]
    return (call.kind == "call" and call.attrs.get("callee") == "fail" and len(call.children) == 2
            and call.children[1].kind == "variant" and call.children[1].attrs.get("tag") == deadline)


def deadline_group(body, ir):
    """Only generated clock refreshes may separate these forwarding calls."""
    # executor, four cancel_after bindings, (refresh, spawn) pairs, joins
    count, remainder = divmod(len(body) - 5, 3)
    if remainder or not 2 <= count <= MAX_FILE_READS or not _parallel_executor(body[0], ir): return None
    if any(n.attrs.get("task_wait") for n in body): return None
    header = body[1:5]
    refreshes, spawns, joins = body[5:-count:2], body[6:-count:2], body[-count:]
    local = {n.attrs.get("binding") for n in (*body[:5], *spawns)}
    if len(local) != count + 5 or not local <= ir.binding_info.keys(): return None
    previous, held, positions, tags = None, set(), set(), []
    for refresh, spawn, join in zip(refreshes, spawns, joins, strict=True):
        if not _implicit_join(join, spawn.attrs.get("binding")): return None
        if not _deadline_read(header, refresh, spawn, ir, positioned=True):
            return None
        if not _clock_refresh(refresh, header, ir): return None
        call = spawn.children[0]
        identity = call.attrs["task_spawn"]
        loans = set(call.attrs["task_holds"])
        name, args = ir.call_parts(call)
        position = read_position(args[1:], ir)
        if position is None or position & (held | local): return None
        positions.update(position)
        if (len(identity) != 2 or identity[0] != spawn.value or type(identity[1]) is not int
                or (previous is not None and identity[1] != previous + 1)
                or not loans <= ir.binding_info.keys() or loans & (held | local | positions)):
            return None
        held.update(loans)
        previous = identity[1]
        gate = ir.functions[name]
        result = gate.attrs.get("return")
        if (result is None or result.name != "error" or result.elem != Ty("usize")
                or spawn.attrs.get("resolved") != result or call.attrs.get("resolved") != result
                or not native_file_parameter(gate.attrs["params"][1], ir)):
            return None
        # Map stops into each gate's own enum before the ordinary implicit
        # join translates that enum into its enclosing function's error type.
        codes = _stop_tags(result, ir)
        if codes is None or not _pure_deadline_gate(gate, codes[1]): return None
        tags.append(codes)
    return DeadlineGroup((body[0], *spawns), header[0].value, header[1].value, tuple(tags))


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
