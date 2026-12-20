"""Complete, top-level fs.write groups for the guarded native build option.

The host must grant exclusive access to ordinary, stable files, with no
external observers or competing users of a shared storage quota. In particular
device/inode identity alone cannot guarantee independent failure on ENOSPC.
Only complete join_all groups without cancellation or deadlines qualify.
"""
from crank_lang.frontend.frontend import Ty, core_module_path
from crank_lang.frontend.traits import source_name
from crank_lang.semantics.task_file_candidates import (
    MAX_FILE_READS, _file_scope, _implicit_join, _parallel_executor,
    mut_name_binding, native_file_parameter,
)


def _literal_bytes(data, ir):
    # The frontend turns a string into view("..."). No expression, bound
    # check, storage loan or host effect can move across an earlier write.
    if data.kind != "call" or "indirect" in data.attrs: return False
    callee, args = ir.call_parts(data)
    return (callee == "view" and len(args) == 1 and args[0].kind == "literal"
            and args[0].attrs.get("resolved") == Ty("str")
            and data.attrs.get("resolved") == Ty("slice", Ty("u8")))


def _write_input(data, ir):
    """Storage read by a captured slice descriptor, including its backing loans."""
    if data.kind != "name" or data.attrs.get("borrowed_projection"): return None
    binding = data.attrs.get("binding")
    info = ir.binding_info.get(binding)
    if (info is None or info.get("type") != Ty("slice", Ty("u8"))
            or data.attrs.get("resolved") != info["type"]): return None
    from crank_lang.semantics.origins import STATIC
    roots = set(info.get("origins") or ())
    if not roots or not (roots - {STATIC}) <= ir.binding_info.keys(): return None
    return roots - {STATIC}


def _write_spawn(node, ir, *, extended=False):
    if (node.kind != "bind" or len(node.children) != 1 or node.attrs.get("task_wait")
            or "task_parallel" in node.attrs): return None
    call = node.children[0]
    if call.kind != "call" or "indirect" in call.attrs: return None
    spawn = call.attrs.get("task_spawn", ())
    if len(spawn) != 2 or spawn[0] != node.value or type(spawn[1]) is not int: return None
    target, args = ir.call_parts(call)
    fn = ir.functions.get(target)
    if fn is None or core_module_path(fn.token) != "fs" or fn.attrs.get("using"): return None
    operation = source_name(fn.value)
    params = fn.attrs.get("params", ())
    if len(params) != len(args): return None
    shared = set()
    if operation == "write" and len(args) == 2:
        data = params[1]
        if (data.attrs.get("type") != Ty("slice", Ty("u8")) or data.attrs.get("mutable")
                or data.attrs.get("readonly")): return None
        if not _literal_bytes(args[1], ir):
            if not extended: return None
            shared = _write_input(args[1], ir)
            if shared is None: return None
    elif not (extended and operation == "sync" and len(args) == 1):
        return None
    file = params[0]
    record = ir.records.get(file.attrs["type"].name)
    if (record is None or core_module_path(record.token) != "host" or source_name(record.value) != "FileAccess"
            or not native_file_parameter(file, ir) or not file.attrs.get("mutable")): return None
    result = fn.attrs.get("return")
    if (result is None or result.name != "error" or result.elem != Ty("void")
            or result != node.attrs.get("resolved") or result != call.attrs.get("resolved")):
        return None
    error = ir.records.get(result.size.name) if isinstance(result.size, Ty) else None
    if error is None or core_module_path(error.token) != "fs" or source_name(error.value) != "Error": return None
    binding = mut_name_binding(args[0])
    handle = ir.binding_info.get(node.attrs.get("binding"), {})
    held = {binding} | shared
    if (binding not in ir.binding_info or binding in shared or set(call.attrs.get("task_holds") or ()) != held
            or handle.get("origins") != held): return None
    if operation == "write" and args[1].kind == "name":
        shared.add(args[1].attrs["binding"])
    return spawn[1], {binding}, shared


def write_group(scope, ir):
    if not _file_scope(scope) or scope.attrs.get("latched"): return None
    body = scope.attrs.get("body", ())
    count, remainder = divmod(len(body) - 1, 2)
    if remainder or not 2 <= count <= MAX_FILE_READS or not _parallel_executor(body[0], ir): return None
    group = tuple(body[:count + 1])
    seen = {n.attrs.get("binding") for n in group}
    if None in seen or len(seen) != len(group): return None
    previous = None
    for spawn, join in zip(group[1:], body[count + 1:]):
        if not _implicit_join(join, spawn.attrs.get("binding")): return None
        write = _write_spawn(spawn, ir)
        if write is None: return None
        number, loans, _ = write
        if loans & seen or (previous is not None and number != previous + 1): return None
        previous = number
        seen.update(loans)
    return group


def native_file_write_groups(body, ir):
    return {id(scope): group for scope in body if (group := write_group(scope, ir))}
