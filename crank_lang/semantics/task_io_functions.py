"""Admission of a whole user call frame, never a recipe for replaying a call.

Inspect the lowered call graph down to bundled operations with a known host
contract. A task may suspend anywhere in that graph. All the captures stay
live until join, including those used only by deferred calls.
"""

from crank_lang.frontend.builtin_registry import having
from crank_lang.frontend.frontend import (
    TASK_CANCEL, TIME_CLOCK, TIME_DURATION, TIME_INSTANT, Ty, core_module_path,
)
from crank_lang.frontend.traits import source_name
from crank_lang.integer_types import LANGUAGE_INTEGERS
from crank_lang.semantics.drop_calls import DropCalls, _node_on_caller, _nodes
from crank_lang.semantics.task_file_candidates import native_file_parameter
from crank_lang.semantics.task_file_writes import _literal_bytes, _write_input


_FILES = {
    'read': 1, 'read_at': 1, 'read_exact': 1, 'read_exact_at': 1, 'read_up_to': 1,
    'read_cancellable': 1, 'read_at_cancellable': 1, 'write': 2, 'write_cancellable': 2, 'sync': 2,
}
_SOCKETS = {
    'Reader': 'net.user_read_half', 'Writer': 'net.user_write_half',
    'Connection': 'net.user_pipe', 'GrantedConnection': 'net.user_grant',
}
_FORBIDDEN = (having('allocates') | having('releases') | having('mutates_allocator')
              | {'assert', 'assert_equal'})
_SCALARS = LANGUAGE_INTEGERS | {'bool', 'f32', 'f64'}


def _effects(root, ir):
    from crank_lang.semantics.task_io import (
        NETWORK_GRANT_STEPS, NETWORK_GRANT_SUSPENDING, _NETWORK_HALF_READS,
        _NETWORK_HALF_WRITES, _WORKER_NETWORK,
    )
    pending = [root]
    seen = set()
    drops = DropCalls(ir)
    kinds = set()
    rights = 0
    while pending:
        target = pending.pop()
        if target in seen: continue
        seen.add(target)
        fn = ir.functions.get(target)
        if fn is None or fn.attrs.get('using') or target in getattr(ir, 'imported', {}): return None
        module, name = core_module_path(fn.token), source_name(fn.value)
        if module == 'fs' and name in _FILES:
            kinds.add('user_file')
            rights |= _FILES[name]
            continue
        if module == 'net':
            if name in {'request_cancel', 'cancel_signal'}: continue
            operation = 'net.' + name
            if operation in NETWORK_GRANT_STEPS | NETWORK_GRANT_SUSPENDING:
                kinds.add('net.user_grant')
            elif operation in _NETWORK_HALF_READS:
                kinds.add('net.user_read_half')
            elif operation in _NETWORK_HALF_WRITES:
                kinds.add('net.user_write_half')
            elif operation in _WORKER_NETWORK:
                kinds.add('net.user_pipe')
            else:
                return None
            continue
        # Apply the same structural checks as the pool, including all
        # expression children and implicit cleanup edges. A second executor
        # or nested scope could wait for this very group.
        reached = []
        pending.extend(drops.of_function(fn))
        for node in _nodes(fn):
            if node.attrs.get('task_spawn') or node.attrs.get('task_join'): return None
            if _node_on_caller(node, ir, reached) is not None: return None
            if node.kind == 'call' and ir.call_parts(node)[0] in _FORBIDDEN: return None
        pending.extend(name for name, _ in reached)
    if len(kinds) != 1: return None
    return kinds.pop(), rights


def _plain_data(ty, ir):
    """Only inline scalar fields. A copied address must never hide another loan."""
    pending, seen = [ty], set()
    while pending:
        item = pending.pop()
        while item.name == 'array': item = item.elem
        if item.name in _SCALARS or item.name in seen: continue
        decl = ir.records.get(item.name)
        if (decl is None or decl.kind != 'type' or not decl.children or
                any(decl.attrs.get(key) for key in ('capability', 'base_atomic', 'drop', 'intrinsic'))):
            return False
        seen.add(item.name)
        pending.extend(field.attrs['type'] for field in decl.children)
    return True


def _captures(params, args, ir, operation):
    from crank_lang.semantics.task_io import _capture_roots

    exclusive, shared, held = set(), set(), set()
    resource = None
    for i, (param, arg) in enumerate(zip(params, args, strict=True)):
        ty = param.attrs['type']
        mutable, readonly = param.attrs['mutable'], param.attrs.get('readonly')
        record = ir.records.get(ty.name)
        module = core_module_path(record.token) if record is not None else None
        name = source_name(record.value) if record is not None else None
        if module == 'net' and name in _SOCKETS:
            if not mutable or _SOCKETS[name] != operation: return None
            if resource is not None: return None
            resource = i
        elif module == 'host' and name == 'FileAccess':
            if not mutable or operation != 'user_file' or not native_file_parameter(param, ir): return None
            if resource is not None: return None
            resource = i
        elif record is not None and record.attrs.get('base_atomic') and readonly:
            pass
        elif module == 'net' and name == 'CancelSignal' and readonly:
            pass
        elif ty == Ty('slice', Ty('u8')):
            if not mutable and not readonly:
                if _literal_bytes(arg, ir): continue
                backing = _write_input(arg, ir)
                if backing is None: return None
                held.update(backing)
                shared.update(backing)
                shared.add(arg.attrs['binding'])
                continue
        elif ty not in (TIME_CLOCK, TIME_DURATION, TIME_INSTANT, TASK_CANCEL) and ty.name not in _SCALARS:
            if not (mutable or readonly) or not _plain_data(ty, ir): return None
        mode = 'mut' if mutable else 'ref' if readonly else None
        roots = _capture_roots(arg, ir, mode)
        if roots is None: return None
        if mode: held.update(roots)
        if mutable:
            if roots & exclusive: return None
            exclusive.update(roots)
        else:
            shared.update(roots)
    if resource is None or exclusive & shared: return None
    return exclusive, shared, held, resource


def _inspect(spawn, ir):
    if spawn.kind != 'bind' or len(spawn.children) != 1 or 'task_parallel' in spawn.attrs: return None
    call = spawn.children[0]
    if call.kind != 'call' or 'indirect' in call.attrs: return None
    meta = call.attrs.get('task_spawn')
    if not meta or len(meta) != 2 or meta[0] != spawn.value or type(meta[1]) is not int: return None
    target, args = ir.call_parts(call)
    fn = ir.functions.get(target)
    if fn is None or core_module_path(fn.token) in {'fs', 'net'}: return None
    params = fn.attrs['params']
    result = fn.attrs['return']
    value = result.elem if result.name == 'error' else result
    if (len(params) != len(args) or value.name not in _SCALARS | {'void'}
            or result != call.attrs.get('resolved') or result != spawn.attrs.get('resolved')):
        return None
    effects = _effects(target, ir)
    if effects is None: return None
    operation, rights = effects
    captures = _captures(params, args, ir, operation)
    if captures is None: return None
    exclusive, shared, held, resource = captures
    handle = ir.binding_info.get(spawn.attrs.get('binding'))
    if (handle is None or held != set(call.attrs.get('task_holds') or ())
            or held != set(handle.get('origins') or ())):
        return None
    return (operation, meta[1], exclusive, shared), rights, resource


def user_io_spawn(spawn, ir):
    """Operation, task number, exclusive roots and shared inputs for the complete call."""
    info = _inspect(spawn, ir)
    return info[0] if info else None


def user_file_right(spawn, ir):
    """All rights needed across every branch and every reachable helper."""
    info = _inspect(spawn, ir)
    if not info or not info[1]: raise ValueError('expected a user file task')
    return info[1]


def user_file_index(spawn, ir):
    """Position of the checked file loan in the actual frame, including helper arguments."""
    info = _inspect(spawn, ir)
    if not info or not info[1]: raise ValueError('expected a user file task')
    return info[2]
