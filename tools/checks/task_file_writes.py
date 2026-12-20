"""Private hosted write experiment. Never selected by a build or runner flag.

The host must grant exclusive access to ordinary, stable files, with no
external observers or competing users of a shared storage quota. In particular
device/inode identity alone cannot guarantee independent failure on ENOSPC.
Only complete join_all groups without cancellation or deadlines qualify.
"""
from crank_lang.backends.c.backend import CBackend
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


def _write_spawn(node, ir):
    if (node.kind != "bind" or len(node.children) != 1 or node.attrs.get("task_wait")
            or "task_parallel" in node.attrs): return None
    call = node.children[0]
    if call.kind != "call" or "indirect" in call.attrs: return None
    spawn = call.attrs.get("task_spawn", ())
    if len(spawn) != 2 or spawn[0] != node.value or type(spawn[1]) is not int: return None
    target, args = ir.call_parts(call)
    fn = ir.functions.get(target)
    if (fn is None or core_module_path(fn.token) != "fs" or source_name(fn.value) != "write"
            or len(args) != 2 or fn.attrs.get("using") or not _literal_bytes(args[1], ir)):
        return None
    params = fn.attrs.get("params", ())
    if len(params) != 2: return None
    file, data = params
    record = ir.records.get(file.attrs["type"].name)
    if (record is None or core_module_path(record.token) != "host" or source_name(record.value) != "FileAccess"
            or not native_file_parameter(file, ir) or not file.attrs.get("mutable")
            or data.attrs.get("type") != Ty("slice", Ty("u8")) or data.attrs.get("mutable")
            or data.attrs.get("readonly")): return None
    result = fn.attrs.get("return")
    if (result is None or result.name != "error" or result.elem != Ty("void")
            or result != node.attrs.get("resolved") or result != call.attrs.get("resolved")):
        return None
    binding = mut_name_binding(args[0])
    handle = ir.binding_info.get(node.attrs.get("binding"), {})
    if (binding not in ir.binding_info or set(call.attrs.get("task_holds") or ()) != {binding}
            or handle.get("origins") != {binding}): return None
    return spawn[1], binding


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
        number, binding = write
        if binding in seen or (previous is not None and number != previous + 1): return None
        previous = number
        seen.add(binding)
    return group


class WriteProbe(CBackend):
    """No emitted-body cache, nested scopes, cancellation, read or mixed groups."""
    task_file_right = 2

    def __init__(self, ir):
        super().__init__(ir)
        self.task_file_pair_experiment = True
        self.task_file_cancel_experiment = False

    def task_file_groups(self, fn):
        return {id(scope): group for scope in fn.children if (group := write_group(scope, self.ir))}
