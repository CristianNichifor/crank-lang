"""crank-stream --allow-c NAME: which part of a guest may use C."""
from crank_lang.frontend.frontend import native_only_feature_token
from crank_lang.frontend.modules import source_libraries

C_EFFECTS = frozenset(('extern', 'unsafe'))


def native_owners(checker):
    """The libraries of a guest whose source holds something that only a native build has, None for base: and core:.

    Ask before the program is lowered. A generic body that no call uses counts as well."""
    if checker.module_imports is None: return frozenset()
    libraries = source_libraries(checker)
    return frozenset(libraries.owner(node.token.file or '') for node in checker.program.children
                     if native_only_feature_token(node) is not None)


def used_effects(graph, checker, owners, names=()):
    """What main can reach, without the extern and unsafe of the named libraries.

    PermissionError for a library with C inputs that is not named, for a name that the guest does not
    import, and for native-only source outside the named libraries. owners is of native_owners."""
    names = frozenset(names)
    libraries = source_libraries(checker) if names else None
    if names and (missing := sorted(names - (set(libraries.owners.values()) - {'project'}))):
        raise PermissionError(f'--allow-c {missing[0]}: the guest imports no library of that name')
    brought = {library.name for library in getattr(checker, 'c_inputs', ())}
    if unnamed := sorted(brought - names):
        raise PermissionError(f'the guest links the C inputs of {unnamed[0]}, which needs --allow-c {unnamed[0]}')
    if not names:
        return {effect for fn in graph.reachable(['main']) for effect in graph.direct(fn)[0]}
    if others := sorted(str(owner) for owner in owners - names - {None}):
        raise PermissionError(f'stream program has forbidden effects: C in {others[0]}, which --allow-c does not name')
    used, seen, pending = set(), set(), [('main', False)]
    while pending:
        state = pending.pop()
        if state in seen: continue
        seen.add(state)
        name, granted = state
        file = getattr(graph.ir.functions[name].token, 'file', '') or ''
        # What base: and core: do, and what the compiler wrote, counts for the code that calls it.
        owner = libraries.owner(file) if file else None
        if owner is not None: granted = owner in names
        effects, edges = graph.direct(name)
        used |= effects.keys() - C_EFFECTS if granted else effects.keys()
        pending += [(edge.target, granted) for edge in edges]
    return used
