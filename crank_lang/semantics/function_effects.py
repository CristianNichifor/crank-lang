"""Conservative, observational may-effect summaries for lowered functions.

This module does not certify purity, termination, or optimization safety. In
particular, ``may_trap`` and ``may_diverge`` are kept separate from state and
resource effects. Unknown syntax and calls fail closed.
"""
from collections import defaultdict, deque
from pathlib import Path

from crank_lang.frontend.builtin_registry import having
from crank_lang.frontend.frontend import ALLOCATOR_NAMES, Node, Ty, expression_children, TRAPPING_NUMERIC_INTRINSICS
from crank_lang.semantics.drop_calls import DropCalls
from crank_lang.semantics.ownership import owns

_KNOWN_NODES = frozenset({
    'bind', 'destructure', 'assign', 'drop', 'return', 'expr', 'expr_stmt',
    'if', 'while', 'for', 'break', 'continue', 'with', 'unsafe', 'defer',
    'name', 'function_ref', 'literal', 'prefix', 'binary', 'call', 'array', 'record', 'variant',
    'member', 'index', 'slice', 'deref', 'cast', 'enum_is', 'enum_take',
    'enum_borrow', 'param',
})
_IO = having("io")
_STATE_OBSERVATION = having("observes_state")
_ALLOCATE = having("allocates")
_RELEASE = having("releases")
_ALLOCATOR_MUTATION = having("mutates_allocator")
_KNOWN_INTRINSICS = having("effect_summary")
_FLAGS = ('may_mutable_state', 'may_io', 'may_allocate', 'may_release',
          'may_allocator_mutation', 'may_foreign', 'may_unknown',
          'may_trap', 'may_diverge')
_UNKNOWN_FLAGS = _FLAGS
_OWNED_VALUE_NODES = frozenset({'call', 'array', 'record', 'variant', 'enum_take',
                                'prefix', 'cast', 'binary'})
_TRAPPING_NODES = frozenset({'binary', 'prefix', 'cast', 'index', 'slice', 'deref',
                             'enum_take', 'enum_is'})
# Known kinds that no rule of _direct_effects reads, such as names and literals.
_INERT_NODES = _KNOWN_NODES - _OWNED_VALUE_NODES - _TRAPPING_NODES - {
    'bind', 'destructure', 'drop', 'assign', 'while', 'for', 'call'}
_TRAPPING_INTRINSICS = frozenset({'fail', 'assert', 'assert_equal'}) | TRAPPING_NUMERIC_INTRINSICS


def effect_names(summary):
    """The reported may-effects as display names, in alphabetical order."""
    return sorted(flag.removeprefix('may_').replace('_', ' ') for flag in _FLAGS if summary[flag])


def _owned(ty, ir):
    return isinstance(ty, Ty) and owns(ty, ir.records)


def _walk(function):
    """The nodes that a rule of _direct_effects reads, in source order, and None for a value that is no node.

    A kind of _INERT_NODES is walked for its operands and not handed out.
    """
    pending = list(reversed(function.children))
    seen = set()
    inert = _INERT_NODES
    while pending:
        node = pending.pop()
        if not isinstance(node, Node):
            yield None
            continue
        identity = id(node)
        if identity in seen:
            continue
        seen.add(identity)
        kind, attrs = node.kind, node.attrs
        if kind not in inert:
            yield node
        # The operands of any other node are its children: expression_children drops
        # the callee and a type operand of a call and adds the fields of a record.
        nested = expression_children(node) if kind == 'call' or 'fields' in attrs else node.children
        if 'body' in attrs or 'else' in attrs or 'arms' in attrs:
            # nested may be the node's own list.
            nested = [*nested]
            for key in ('body', 'else', 'arms'):
                nested.extend(attrs.get(key, ()))
        if nested:
            pending.extend(reversed(nested))


def _direct_effects(ir, function, drops):
    origins, reasons, targets = {}, set(), {}

    def observe(flag, reason, node):
        origins.setdefault(flag, (reason, node.token))
        reasons.add(reason)

    def unknown(reason, node):
        for flag in _UNKNOWN_FLAGS:
            observe(flag, reason, node)

    if function.value in getattr(ir, 'imported', {}):
        unknown('imported-function-body-unavailable', function)
    for target, node in drops.of_function(function).items():
        if target in ir.functions:
            targets[target] = node
        else:
            # A Cleanup body outside the program is no vertex of the call graph: it fails closed here.
            unknown('cleanup-body-unavailable:' + target, node)
    for parameter in function.attrs.get('params', ()):
        if (_owned(parameter.attrs.get('type'), ir) and not
                (parameter.attrs.get('readonly') or parameter.attrs.get('mutable'))):
            observe('may_release', 'owned-parameter-cleanup', parameter)
        if parameter.attrs.get('mutable') or parameter.attrs.get('mut'):
            observe('may_mutable_state', 'mutable-parameter', parameter)
    for node in _walk(function):
        if node is None:
            unknown('unknown-node-value', function)
            continue
        kind = node.kind
        if kind not in _KNOWN_NODES:
            unknown('unknown-node:' + kind, node)
        if kind in {'bind', 'destructure'} and _owned(node.attrs.get('resolved'), ir):
            observe('may_release', 'owned-local-cleanup', node)
        if kind == 'drop' and _owned(node.attrs.get('type'), ir):
            observe('may_release', 'owned-drop', node)
        if kind == 'assign' and node.attrs.get('replaces_owner'):
            observe('may_release', 'owned-field-replacement', node)
        if kind in _OWNED_VALUE_NODES and _owned(node.attrs.get('resolved'), ir):
            if not (kind == 'prefix' and node.value in {'ref', 'mut'}):
                observe('may_release', 'owned-temporary-cleanup', node)
        if kind in {'assign', 'drop'} or kind == 'prefix' and node.value == 'mut':
            observe('may_mutable_state', 'write-or-mutable-place', node)
        if kind in {'while', 'for'}:
            observe('may_diverge', 'loop-may-diverge', node)
        if kind in _TRAPPING_NODES:
            observe('may_trap', 'operation-may-trap:' + kind, node)
        if kind != 'call':
            continue
        if node.attrs.get('indirect'):
            unknown('indirect-call', node)
            continue
        target, args = ir.call_parts(node)
        if target in ir.functions:
            targets.setdefault(target, node)
            if any(arg.kind == 'prefix' and arg.value == 'mut' for arg in args):
                observe('may_mutable_state', 'mut-argument-write', node)
        elif target in ir.foreign_functions:
            unknown('foreign-call:' + target, node)
        elif target not in _KNOWN_INTRINSICS:
            unknown('unknown-intrinsic:' + target, node)
        else:
            # Intrinsics may trap on bounds, exhaustion or runtime preconditions.
            observe('may_trap', 'intrinsic-may-trap:' + target, node)
            if target in _IO:
                observe('may_io', 'io:' + target, node)
            if target in _STATE_OBSERVATION:
                observe('may_mutable_state', 'state-observation:' + target, node)
            if target in _ALLOCATE:
                observe('may_allocate', 'allocation:' + ALLOCATOR_NAMES.get(target, target), node)
            if target in _RELEASE or target in _ALLOCATOR_MUTATION:
                observe('may_release', 'release:' + target, node)
            if target in _ALLOCATOR_MUTATION:
                observe('may_allocator_mutation', 'allocator-mutation:' + target, node)
            if target in _TRAPPING_INTRINSICS:
                observe('may_trap', 'may-trap:' + target, node)
    if getattr(ir, 'native_providers', {}) and 'may_release' in origins:
        unknown('provider-backed-cleanup-callback', function)
    return origins, reasons, targets


def _origin(operation, token, chain, file):
    return {'operation': operation, 'call_chain': chain,
            'file': file, 'line': token.line, 'column': token.col}


def _source_files(ir):
    source_folder = getattr(ir, 'source_folder', None)
    files = {}

    def source_file(file):
        if file not in files:
            path = Path(file)
            files[file] = (path.relative_to(source_folder).as_posix()
                           if source_folder and path.is_relative_to(source_folder) else file)
        return files[file]
    return source_file


def _callers(calls):
    """callee -> its callers, in the order of calls."""
    reverse = defaultdict(list)
    for caller, targets in calls.items():
        for target in targets:
            reverse[target].append(caller)
    return reverse


def _first_paths(observers, reverse):
    """function -> the callee through which it first reaches the observers, None for an observer itself."""
    # Breadth-first from direct observations makes the first discovered
    # path a shortest call chain, including implicit Cleanup calls.
    following = dict.fromkeys(observers)
    pending = deque(following)
    while pending:
        target = pending.popleft()
        for caller in reverse[target]:
            if caller not in following:
                following[caller] = target
                pending.append(caller)
    return following


def _path_finder(seeds, reverse, flags):
    """flag -> its first paths, for each of flags. The result of a flag is shared and must not be changed.

    The seeds are read once for all flags. A search depends only on the functions that
    observe the flag themselves and on their order, so flags observed by the same functions,
    as may_foreign and may_unknown always are, are answered by one search.
    """
    observers = {flag: [] for flag in flags}
    for name, (direct, _) in seeds.items():
        for flag in direct:
            if flag in observers:
                observers[flag].append(name)
    searched = {}

    def first_paths(flag):
        key = tuple(observers[flag])
        if key not in searched:
            searched[key] = _first_paths(key, reverse)
        return searched[key]
    return first_paths


def _reached_origins(ir, roots, flags):
    """root -> {flag: origin} for each of flags the root may have, as compute_function_effects reports it.

    Only the functions that the roots reach are read. A flag of a function and its
    shortest chain depend on that function and its callees, and the functions reached
    keep the name order of the whole program, so each search meets them in the order
    of the full analysis and settles on the same witness.

    This holds for direct observations. The witness of a recursive cycle is placed by
    a walk that starts from every function of the program, so may_diverge is refused.
    """
    if 'may_diverge' in flags:
        raise ValueError('the origin of may_diverge depends on the whole program')
    functions, drops, scans = ir.functions, DropCalls(ir), {}
    pending = sorted(name for name in roots if name in functions)
    while pending:
        name = pending.pop()
        if name not in scans:
            scans[name] = _direct_effects(ir, functions[name], drops)
            pending.extend(target for target in scans[name][2] if target not in scans)
    seeds, calls = {}, {}
    for name in sorted(scans):
        direct, reasons, calls[name] = scans[name]
        seeds[name] = direct, reasons
    reverse, source_file = _callers(calls), _source_files(ir)
    first_paths = _path_finder(seeds, reverse, flags)
    found = {name: {} for name in sorted(roots) if name in seeds}
    for flag in flags:
        following = first_paths(flag)
        for name, witnesses in found.items():
            if name not in following:
                continue
            chain = [name]
            while following[chain[-1]] is not None:
                chain.append(following[chain[-1]])
            operation, token = seeds[chain[-1]][0][flag]
            witnesses[flag] = _origin(operation, token, chain, source_file(token.file))
    return found


def compute_function_effects(ir, *, origins=True, roots=None):
    """Return deterministic conservative may-effect summaries without mutation."""
    seeds, calls, drops = {}, {}, DropCalls(ir)
    for name, function in sorted(ir.functions.items()):
        direct, reasons, calls[name] = _direct_effects(ir, function, drops)
        seeds[name] = direct, reasons

    # Kahn elimination leaves recursive components and their callers.
    outdegree = {name: len(targets) for name, targets in calls.items()}
    reverse = _callers(calls)
    sinks = deque(name for name, degree in outdegree.items() if degree == 0)
    while sinks:
        target = sinks.popleft()
        for caller in reverse[target]:
            outdegree[caller] -= 1
            if outdegree[caller] == 0:
                sinks.append(caller)
    # Follow one remaining edge from each live vertex. Every path reaches
    # a cycle, so a witness on that cycle propagates to all its predecessors.
    visited = set()
    for name, degree in outdegree.items():
        if not degree:
            continue
        seeds[name][1].add('recursive-call-cycle')
        path = {}
        while name not in visited and name not in path:
            next_name = min(target for target in calls[name] if outdegree[target])
            path[name] = next_name
            name = next_name
        if name in path:
            edge = calls[name][path[name]]
            seeds[name][0].setdefault('may_diverge', ('recursive-call-cycle', edge.token))
        visited.update(path)

    source_file = _source_files(ir)
    # The cycle witnesses above are seeds too, so the finder reads the seeds only now.
    first_paths = _path_finder(seeds, reverse, _FLAGS)
    result = {name: {'version': 1, **dict.fromkeys(_FLAGS, False)} for name in seeds}
    effectful = set()
    for flag in _FLAGS:
        following = first_paths(flag)
        effectful.update(following)
        # A callee precedes its callers in breadth-first order, so a caller's
        # chain extends a finished one. Each summary gets a list of its own.
        chains = {}
        for name, target in following.items():
            result[name][flag] = True
            if not origins:
                continue
            if roots is None:
                chain = chains[name] = [name] if target is None else [name, *chains[target]]
            elif name in roots:
                chain = [name]
                while following[chain[-1]] is not None:
                    chain.append(following[chain[-1]])
            else:
                continue
            operation, token = seeds[chain[-1]][0][flag]
            result[name].setdefault('origins', {})[flag] = _origin(operation, token, chain, source_file(token.file))
    for name, summary in result.items():
        summary['reasons'] = sorted(seeds[name][1] | {
            'callee:' + target for target in calls[name] if target in effectful})
        if origins:
            summary.setdefault('origins', {})
    return result


# Loan checking controls mutation, and the worker runtimes retain their usual
# traps and loops. Compute workers cannot use the allocator or cross into I/O.
_COMPUTE_FORBIDDEN = ('may_unknown', 'may_foreign', 'may_io', 'may_allocate',
                      'may_allocator_mutation', 'may_release')


def _describe_origin(operation, chain, file, line, column):
    from crank_lang.semantics.host_uses import readable
    chain = ' -> '.join(readable(name) for name in chain if not name.startswith('__task_spawn_'))
    return f'{operation} at {file}:{line}:{column}; call chain: {chain} -> {operation}'


def check_compute_worker_effects(ir, roots):
    roots = set(roots)
    if not roots:
        return
    # A worker answers for what it reaches, so the rest of the program is not read.
    witnesses = _reached_origins(ir, roots, _COMPUTE_FORBIDDEN)
    for name in sorted(roots):
        for flag in _COMPUTE_FORBIDDEN:
            if flag in witnesses[name]:
                witness = witnesses[name][flag]
                origin = _describe_origin(witness['operation'], witness['call_chain'], witness['file'],
                                          witness['line'], witness['column'])
                raise ValueError(f'compute-only worker forbids {flag.removeprefix("may_")}: {origin}')


def check_worker_host_effects(graph, roots, effects, message):
    """Keep admission and grant diagnostics, with the originating operation."""
    if not effects:
        return
    parents = dict.fromkeys(sorted(set(roots)))
    pending = deque(parents)
    while pending:
        name = pending.popleft()
        uses, edges = graph.direct(name)
        for effect in sorted(uses.keys() & effects):
            operation, node = uses[effect]
            token = node.token
            chain = [name]
            while parents[chain[-1]] is not None:
                chain.append(parents[chain[-1]])
            origin = _describe_origin(operation, reversed(chain), token.file, token.line, token.col)
            raise ValueError(f'{message}; {origin}')
        for edge in edges:
            if edge.target not in parents:
                parents[edge.target] = name
                pending.append(edge.target)
