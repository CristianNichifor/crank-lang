"""Conservative, observational may-effect summaries for lowered functions.

This module does not certify purity, termination, or optimization safety. In
particular, ``may_trap`` and ``may_diverge`` are kept separate from state and
resource effects. Unknown syntax and calls fail closed.
"""
from collections import defaultdict, deque

from crank_lang.frontend.frontend import ALLOCATOR_FORMS, ALLOCATOR_NAMES, Node, Ty, expression_children, NUMERIC_INTRINSICS, TRAPPING_NUMERIC_INTRINSICS
from crank_lang.semantics.drop_calls import DropCalls
from crank_lang.semantics.ownership import owns

_KNOWN_NODES = frozenset({
    'bind', 'destructure', 'assign', 'drop', 'return', 'expr', 'expr_stmt',
    'if', 'while', 'for', 'break', 'continue', 'with', 'unsafe', 'defer',
    'name', 'function_ref', 'literal', 'prefix', 'binary', 'call', 'array', 'record', 'variant',
    'member', 'index', 'slice', 'deref', 'cast', 'enum_is', 'enum_take',
    'enum_borrow', 'param',
})
_IO = frozenset({'print', 'read_stdin', 'write_stdout', 'write_stderr', 'host_path_open', 'host_file_sync', 'host_dir_create', 'host_dir_change', 'host_dir_rename', 'host_dir_mode', 'host_file_read', 'host_file_read_at', 'host_file_write', 'host_file_close', 'host_stdin_read', 'host_dir_open', 'host_dir_open_file', 'host_dir_list',
                 'allocator_read_stdin', 'allocator_read_file', 'os.args', 'os.env', 'IO'})
_STATE_OBSERVATION = frozenset({'identity_token', 'live_allocations', '__time_monotonic_ns'})
_ALLOCATE = frozenset({'buffer_reserve', 'buffer_fill', 'clone', 'bytebuf_with_capacity', 'bytebuf_with_capacity_in',
                       'read_stdin', 'slab_reserve', 'slab_push', 'buffer', 'arena', 'arena_from_slice', 'arena_from_address', 'native_allocator',
                       'system_allocator', 'allocator_of', *ALLOCATOR_FORMS.values(),
                       'allocator_bytebuf_with_capacity', 'arena_reserve',
                       'allocator_read_stdin', 'allocator_read_file', 'os.args', 'os.env',
                       'buffer_push', 'buffer_grow', 'buffer_append', 'buffer_replace',
                       'buffer_swap_remove', 'bytebuf_reserve',
                       'bytebuf_append_slice'})
_RELEASE = frozenset({'buffer_pop', 'buffer_replace', 'buffer_swap_remove',
                      'bytebuf_clear', 'arena_reset'})
_ALLOCATOR_MUTATION = frozenset({'bytebuf_with_capacity_in', 'slab_push', 'slab_clear', *ALLOCATOR_FORMS.values(), 'allocator_bytebuf_with_capacity',
                                 'allocator_read_stdin', 'allocator_read_file', 'os.args', 'os.env',
                                 'arena_reserve', 'arena_reset', 'buffer_push',
                                 'buffer_pop', 'buffer_grow', 'buffer_append', 'buffer_replace',
                                 'buffer_swap_remove', 'bytebuf_reserve',
                                 'bytebuf_append_slice', 'bytebuf_clear'})
_KNOWN_INTRINSICS = frozenset({'slab_reserve', 'slab_push', 'slab_clear',
    'view', 'fail', 'assert', 'assert_eq', 'sqrt', 'bytes_move', 'load_le', 'store_le', 'f64_to_bits', 'f32_to_bits', 'f64_from_bits', 'f32_from_bits', 'buffer', 'identity_token',
    'live_allocations', 'buffer_capacity', 'bytebuf_len', 'bytebuf_capacity',
    'closure_env_address', 'closure_env_read',
    'arena', 'arena_from_slice', 'arena_from_address', 'arena_reserve', 'arena_remaining', 'arena_reset',
    'native_allocator', 'system_allocator',
    'allocator_bytebuf_with_capacity', 'buffer_push', 'buffer_pop', 'buffer_grow', 'buffer_append',
    'buffer_replace', 'buffer_swap_remove', 'buffer_swap', 'bytebuf_reserve',
    'bytebuf_append_slice', 'bytebuf_clear', 'bytebuf_into_bytes', 'id_index',
}) | _ALLOCATE | _IO | _STATE_OBSERVATION | NUMERIC_INTRINSICS
_FLAGS = ('may_mutable_state', 'may_io', 'may_allocate', 'may_release',
          'may_allocator_mutation', 'may_foreign', 'may_unknown',
          'may_trap', 'may_diverge')
_UNKNOWN_FLAGS = _FLAGS
_OWNED_VALUE_NODES = frozenset({'call', 'array', 'record', 'variant', 'enum_take',
                                'prefix', 'cast', 'binary'})
_TRAPPING_NODES = frozenset({'binary', 'prefix', 'cast', 'index', 'slice', 'deref',
                             'enum_take', 'enum_is'})


def _owned(ty, ir):
    return isinstance(ty, Ty) and owns(ty, ir.records)


def _unknown(flags, reasons, reason):
    for flag in _UNKNOWN_FLAGS:
        flags[flag] = True
    reasons.add(reason)


def _walk(function):
    pending = list(function.children)
    seen = set()
    while pending:
        node = pending.pop()
        if not isinstance(node, Node):
            yield None
            continue
        if id(node) in seen:
            continue
        seen.add(id(node))
        yield node
        pending.extend(expression_children(node))
        for key in ('body', 'else', 'arms'):
            pending.extend(node.attrs.get(key, ()))


def compute_function_effects(ir):
    """Return deterministic conservative may-effect summaries without mutation."""
    seeds, calls, drops = {}, {}, DropCalls(ir)
    for name, function in sorted(ir.functions.items()):
        flags, reasons, targets = {key: False for key in _FLAGS}, set(), set(drops.of_function(function))
        params = function.attrs.get('params', ())
        for parameter in params:
            if _owned(parameter.attrs.get('type'), ir):
                flags['may_release'] = True
                reasons.add('owned-parameter-cleanup')
            if parameter.attrs.get('mutable') or parameter.attrs.get('mut'):
                flags['may_mutable_state'] = True
                reasons.add('mutable-parameter')
        for node in _walk(function):
            if node is None:
                _unknown(flags, reasons, 'unknown-node-value'); continue
            kind = node.kind
            if kind not in _KNOWN_NODES:
                _unknown(flags, reasons, 'unknown-node:' + kind)
            if kind in {'bind', 'destructure'} and _owned(node.attrs.get('resolved'), ir):
                flags['may_release'] = True; reasons.add('owned-local-cleanup')
            if kind == 'drop' and _owned(node.attrs.get('type'), ir):
                flags['may_release'] = True; reasons.add('owned-drop')
            if kind == 'assign' and node.attrs.get('replaces_owner'):
                flags['may_release'] = True; reasons.add('owned-field-replacement')
            if kind in _OWNED_VALUE_NODES and _owned(node.attrs.get('resolved'), ir):
                if not (kind == 'prefix' and node.value in {'ref', 'mut'}):
                    flags['may_release'] = True; reasons.add('owned-temporary-cleanup')
            if kind in {'assign', 'drop'} or kind == 'prefix' and node.value == 'mut':
                flags['may_mutable_state'] = True; reasons.add('write-or-mutable-place')
            if kind in {'while', 'for'}:
                flags['may_diverge'] = True; reasons.add('loop-may-diverge')
            if kind in _TRAPPING_NODES:
                flags['may_trap'] = True; reasons.add('operation-may-trap:' + kind)
            if kind == 'call' and node.attrs.get('indirect'):
                # The callee is a runtime value; any non-capturing function may run.
                _unknown(flags, reasons, 'indirect-call')
            elif kind == 'call':
                target, args = ir.call_parts(node)
                if target in ir.functions:
                    targets.add(target)
                    if any(arg.kind == 'prefix' and arg.value == 'mut' for arg in args):
                        flags['may_mutable_state'] = True; reasons.add('mut-argument-write')
                elif target in ir.foreign_functions:
                    _unknown(flags, reasons, 'foreign-call:' + target)
                    flags['may_foreign'] = True
                elif target not in _KNOWN_INTRINSICS:
                    _unknown(flags, reasons, 'unknown-intrinsic:' + target)
                else:
                    # Intrinsic implementations may trap because of bounds,
                    # exhaustion, or runtime preconditions. Keep this broad
                    # until each intrinsic has a reviewed trap contract.
                    flags['may_trap'] = True
                    reasons.add('intrinsic-may-trap:' + target)
                    if target in _IO: flags['may_io'] = True; reasons.add('io:' + target)
                    if target in _STATE_OBSERVATION: flags['may_mutable_state'] = True; reasons.add('state-observation:' + target)
                    if target in _ALLOCATE: flags['may_allocate'] = True; reasons.add('allocation:' + ALLOCATOR_NAMES.get(target, target))
                    if target in _RELEASE or target in _ALLOCATOR_MUTATION:
                        flags['may_release'] = True; reasons.add('release:' + target)
                    if target in _ALLOCATOR_MUTATION: flags['may_allocator_mutation'] = True; reasons.add('allocator-mutation:' + target)
                    if target in {'fail', 'assert', 'assert_eq'} | TRAPPING_NUMERIC_INTRINSICS: flags['may_trap'] = True; reasons.add('may-trap:' + target)
        if getattr(ir, 'native_providers', {}) and flags['may_release']:
            _unknown(flags, reasons, 'provider-backed-cleanup-callback')
            flags['may_foreign'] = True
        seeds[name], calls[name] = (flags, reasons), targets

    # Kahn elimination leaves recursive SCCs and their callers. Both can
    # diverge through a call chain, and this is linear in graph size.
    outdegree = {name: len(targets) for name, targets in calls.items()}
    reverse = defaultdict(set)
    for caller, targets in calls.items():
        for target in targets: reverse[target].add(caller)
    sinks = deque(name for name, degree in outdegree.items() if degree == 0)
    while sinks:
        target = sinks.popleft()
        for caller in reverse[target]:
            outdegree[caller] -= 1
            if outdegree[caller] == 0: sinks.append(caller)
    for name, degree in outdegree.items():
        if degree:
            seeds[name][0]['may_diverge'] = True
            seeds[name][1].add('recursive-call-cycle')

    summaries = {name: dict(flags) for name, (flags, _) in seeds.items()}
    pending = deque(name for name, flags in summaries.items() if any(flags.values()))
    propagated = set(pending)
    while pending:
        target = pending.popleft()
        propagated.discard(target)
        for caller in reverse[target]:
            before = tuple(summaries[caller][flag] for flag in _FLAGS)
            for flag in _FLAGS: summaries[caller][flag] |= summaries[target][flag]
            after = tuple(summaries[caller][flag] for flag in _FLAGS)
            if before != after and caller not in propagated:
                pending.append(caller); propagated.add(caller)
    result = {}
    for name in sorted(summaries):
        reasons = set(seeds[name][1])
        reasons.update('callee:' + target for target in sorted(calls[name])
                       if any(summaries[target][flag] for flag in _FLAGS))
        result[name] = {'version': 1, **summaries[name],
                        'reasons': sorted(reasons)}
    return result
