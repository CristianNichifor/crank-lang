"""Checked groups for opt-in parallel file I/O. Live files still need a runtime guard."""

from crank_lang.frontend.frontend import core_module_path
from crank_lang.frontend.traits import source_name
from crank_lang.semantics.task_file_candidates import (
    _file_scope, _implicit_join, _parallel_executor, _read_spawn,
    native_file_parameter, placed_file_groups,
)
from crank_lang.semantics.task_file_writes import _write_spawn


MAX_IO_GROUP = 32
_RIGHTS = {"read": 1, "read_at": 1, "write": 2, "sync": 2}


def io_operation(spawn, ir):
    """Bundled operation name for reports and rights checks. No eligibility implied."""
    if spawn.kind != "bind" or len(spawn.children) != 1: return None
    call = spawn.children[0]
    if call.kind != "call" or "indirect" in call.attrs or not call.attrs.get("task_spawn"): return None
    target, _ = ir.call_parts(call)
    fn = ir.functions.get(target)
    if fn is None or core_module_path(fn.token) != "fs": return None
    name = source_name(fn.value)
    return name if name in _RIGHTS else None


def io_right(spawn, ir):
    operation = io_operation(spawn, ir)
    if operation is None: raise ValueError("expected a direct file task")
    return _RIGHTS[operation]


def io_group(scope, ir):
    """Return (executor, *spawns) only for an entire unconditional join_all scope.

    All exclusive loans must be disjoint, including backing roots. Early
    capture of a read offset or write slice may share other inputs but must
    never observe storage that another task can change.
    """
    if not _file_scope(scope) or scope.attrs.get("latched"): return None
    body = scope.attrs.get("body", ())
    count, remainder = divmod(len(body) - 1, 2)
    if remainder or not 2 <= count <= MAX_IO_GROUP or not _parallel_executor(body[0], ir): return None
    group = tuple(body[:count + 1])
    local = {node.attrs.get("binding") for node in group}
    if None in local or len(local) != len(group): return None
    exclusive, shared = set(), set()
    previous = None
    for spawn, join in zip(group[1:], body[count + 1:]):
        if not _implicit_join(join, spawn.attrs.get("binding")): return None
        operation = io_operation(spawn, ir)
        if operation is None: return None
        if _RIGHTS[operation] == 1:
            access = _read_spawn(spawn, ir)
            if access is None: return None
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


def native_io_groups(body, ir):
    return placed_file_groups(body, lambda scope: io_group(scope, ir))


def windows_file_group(group, ir):
    """The Windows CRT must not allocate a new descriptor inside a worker.

    read_at reopens the held object and needs a fresh descriptor. A limited
    supply could change which spawn fails. Keep the whole scope on the caller.
    Windows has no core:dir write grant. Deadline groups carry additional
    control state and are POSIX-only.
    """
    return isinstance(group, tuple) and all(io_operation(spawn, ir) == "read"
                                            for spawn in group[1:])
