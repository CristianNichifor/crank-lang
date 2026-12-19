"""Private caller-thread cancellation for a single direct, implicitly joined read."""

from crank_lang.frontend.modules import builtin_module_name
from crank_lang.semantics.task_file_candidates import _implicit_join, _parallel_executor, _read_spawn


def single_read(body, emitter):
    """Only intercept a plain fs.read when its join can propagate task.Error."""
    if len(body) != 3 or emitter.memory_limit is not None or emitter.return_type.name != "error":
        return None
    executor, spawn, join = body
    ir = emitter.ir
    if (not _parallel_executor(executor, ir) or not _implicit_join(join, spawn.attrs.get("binding"))
            or _read_spawn(spawn, ir) is None or len(ir.call_parts(spawn.children[0])[1]) != 2):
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
    return spawn, join.children[0], tags["Cancelled"], tags["DeadlineExceeded"]


def emit_single_read(emitter, candidate):
    """Keep normal call, rights checks, result and cleanup. Override only a stopped join."""
    spawn, attempt, cancelled, deadline = candidate
    previous = emitter.fresh("previous_slot")
    stop = emitter.fresh("read_stop")
    emitter.line(f"uni_u32 {stop} = 0;")
    emitter.line("#if UNI_TASK_FILE_CANCEL_ENABLED")
    emitter.line(f"uni_task_file_slot {previous} = uni_task_file_single_enter();")
    emitter.line("#endif")
    emitter.stmt(spawn)
    emitter.line("#if UNI_TASK_FILE_CANCEL_ENABLED")
    emitter.line(f"{stop} = uni_task_file_single_leave({previous}, {cancelled}u, {deadline}u);")
    emitter.line("#endif")
    emitter.env[("@read_stop", id(attempt))] = stop
