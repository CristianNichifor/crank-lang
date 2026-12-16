"""Conservative callback effects for native-provider-enabled programs.

This is a may-effect analysis, NOT an exact cleanup trace. Every owned
parameter/local/value temporary can require cleanup on some edge, even if a
particular return transfers it. Overapproximation deliberately sacrifices
purity, never lifetime or cleanup behavior. Readonly places/aliases are not
owned value temporaries. Unknown constructs and intrinsics are effectful.

No summary is published for provider-free programs. Verification recomputes
from current lowered IR rather than trusting a stale dictionary/certificate.
"""
from collections import defaultdict, deque
from crank_lang.frontend.frontend import Ty, Node, expression_children, NUMERIC_INTRINSICS
from crank_lang.semantics.ownership import owns

FIELD = 'native_callback_effects'
FLAG = 'unknown_native_provider'
# These operations neither allocate through nor release a native provider.
# Future intrinsics are effectful until explicitly reviewed here.
_NO_CALLBACK_INTRINSICS = frozenset({
    'view', 'fail', 'assert', 'assert_eq', 'sqrt', 'bytes_move', 'load_le', 'store_le', 'buffer_swap', 'f64_to_bits', 'f32_to_bits', 'f64_from_bits', 'f32_from_bits', 'print', 'write_stdout', 'write_stderr', 'host_path_open', 'host_file_sync', 'host_dir_create', 'host_dir_change', 'host_dir_rename', 'host_dir_mode', 'host_file_read', 'host_file_read_at', 'host_file_write', 'host_file_close', 'host_stdin_read', 'host_dir_open', 'host_dir_open_file', 'host_dir_list',
    'identity_token', 'live_allocations', '__time_monotonic_ns', 'buffer_capacity', 'bytebuf_len', 'bytebuf_capacity',
    'closure_env_address', 'closure_env_read',
    'arena_remaining', 'arena_reset', 'system_allocator', 'allocator_of',
}) | NUMERIC_INTRINSICS
_KNOWN_NODES = frozenset({
    'bind', 'destructure', 'assign', 'drop', 'return', 'expr', 'expr_stmt',
    'if', 'while', 'for', 'break', 'continue', 'with', 'unsafe', 'defer',
    'name', 'literal', 'prefix', 'binary', 'call', 'array', 'record', 'variant',
    'member', 'index', 'slice', 'deref', 'cast', 'enum_is', 'enum_take',
    'enum_borrow', 'param',
})
# These create/capture owned values rather than merely inspect a borrowed place.
# Prefix move/try are conservative even if a later handoff succeeds.
_VALUE_NODES = frozenset({'call', 'array', 'record', 'variant', 'enum_take', 'prefix', 'cast', 'binary'})


def compute_native_callback_effects(ir):
    """Return may-callback summaries; do not mutate the supplied program."""
    seeds, callees = {}, {}
    def owning(ty):
        if not isinstance(ty, Ty):
            return False
        return owns(ty, ir.records)
    for name, function in ir.functions.items():
        reasons, calls = set(), set()
        for parameter in function.attrs.get('params', ()):
            # Mutable owners are conservatively effectful even if the body only
            # reads them. Use a readonly/ref formal for policy/read-only proofs.
            if not parameter.attrs.get('readonly') and owning(parameter.attrs.get('type')):
                reasons.add('owned-or-mutable-owner-parameter')
        pending = list(function.children)
        seen = set()
        while pending:
            node = pending.pop()
            if not isinstance(node, Node):
                reasons.add('unknown-node-value')
                continue
            if id(node) in seen:
                continue
            seen.add(id(node))
            kind = node.kind
            if kind not in _KNOWN_NODES:
                reasons.add('unknown-node:' + kind)
            if kind == 'bind' and not node.attrs.get('borrow_alias') and owning(node.attrs.get('resolved')):
                reasons.add('owned-local')
            if kind == 'destructure':
                if any(owning(binding.attrs.get('resolved')) for binding in node.attrs.get('bindings', ())):
                    reasons.add('owned-destructure-binding')
            if kind == 'for' and not (node.attrs.get('borrow_alias') or node.attrs.get('mutable')):
                ty = node.children[0].attrs.get('resolved') if node.children else None
                if isinstance(ty, Ty) and owning(ty.elem):
                    reasons.add('owned-iteration-binding')
            if kind == 'drop' and owning(node.attrs.get('type')):
                reasons.add('owned-drop')
            if kind in _VALUE_NODES and owning(node.attrs.get('resolved')):
                # Explicit ref/mut prefixes capture addresses, not ownership.
                if not (kind == 'prefix' and node.value in {'ref', 'mut'}):
                    reasons.add('owned-value-or-staging')
            if kind == 'call':
                target, _ = ir.call_parts(node)
                if target in ir.functions:
                    calls.add(target)
                elif target in ir.foreign_functions:
                    reasons.add('foreign-call')
                elif target not in _NO_CALLBACK_INTRINSICS:
                    reasons.add('callback-or-unknown-intrinsic:' + target)
            pending.extend(expression_children(node))
            for attribute in ('body', 'else', 'arms'):
                pending.extend(node.attrs.get(attribute, ()))
        seeds[name], callees[name] = reasons, calls
    reverse = defaultdict(set)
    for caller, targets in callees.items():
        for target in targets:
            reverse[target].add(caller)
    effects = {name: bool(reasons) for name, reasons in seeds.items()}
    pending = deque(name for name, value in effects.items() if value)
    while pending:
        for caller in reverse[pending.popleft()]:
            if not effects[caller]:
                effects[caller] = True
                pending.append(caller)
    return {name: {'version': 1, 'checked': True, 'may_callback': effects[name],
                   'reasons': sorted(seeds[name] | {'callee:' + target for target in callees[name] if effects[target]})}
            for name in ir.functions}


def analyze_native_callback_effects(ir):
    if not getattr(ir, 'native_providers', {}):
        return
    summaries = compute_native_callback_effects(ir)
    for name, function in ir.functions.items():
        function.attrs[FIELD] = summaries[name]
        effects = function.attrs.get('allocator_effects')
        if not isinstance(effects, dict) or effects.get('checked') is not True:
            raise ValueError('Missing checked allocator effects for ' + name)
        effects.pop(FLAG, None)
        if summaries[name]['may_callback']:
            effects[FLAG] = True


def verify_native_callback_effects(ir):
    """Fail if producer evidence was removed, forged or stale after IR edits."""
    if not getattr(ir, 'native_providers', {}):
        if any(FIELD in function.attrs or FLAG in function.attrs.get('allocator_effects', {})
               for function in ir.functions.values()):
            raise ValueError('Native callback evidence without provider declarations')
        return
    for name, summary in compute_native_callback_effects(ir).items():
        function = ir.functions[name]
        if function.attrs.get(FIELD) != summary:
            raise ValueError('Stale or malformed native callback effects for ' + name)
        effects = function.attrs.get('allocator_effects', {})
        if (summary['may_callback'] and effects.get(FLAG) is not True
                or not summary['may_callback'] and FLAG in effects):
            raise ValueError('Native callback allocation summary mismatch for ' + name)


def require_native_callback_free(ir, name):
    if not getattr(ir, 'native_providers', {}):
        return
    verify_native_callback_effects(ir)
    if ir.functions[name].attrs[FIELD]['may_callback']:
        raise ValueError('Key-policy helper may invoke native allocator callbacks: ' + name)
