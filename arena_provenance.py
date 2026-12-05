"""Bounded flat-arena provenance and post-drop invalidation checks.

Arena identities are binding IDs, including symbolic mutable Arena parameters.
Only explicit arena allocation may introduce a dependency. Ordinary helper
arguments carrying one are rejected until transfer and effect summaries exist.
"""
from frontend import Fault, Ty, VOID, expression_children, ARENA_INTRINSICS
from ownership import owns


def fail(node, message):
    raise Fault('E172', message, node.token)


def walk(node):
    yield node
    for child in expression_children(node):
        yield from walk(child)
    for key in ('body', 'else'):
        for child in node.attrs.get(key, ()):
            yield from walk(child)


def contains_arena(ty, records):
    seen, pending = set(), [ty]
    while pending:
        item = pending.pop()
        if item.name == 'Arena':
            return True
        if item in seen:
            continue
        seen.add(item)
        if item.elem is not None:
            pending.append(item.elem)
        pending.extend(item.args)
        declaration = records.get(item.name)
        if declaration is not None:
            pending.extend(field.attrs['type'] for field in declaration.children)
    return False


def rooted_type(ty):
    while ty.name == 'error':
        ty = ty.elem
    return ty.name in {'Arena', 'buffer', 'slice'}


class ArenaProvenance:
    def __init__(self, ir):
        self.ir = ir
        self.info = ir.binding_info
        self.summaries = {name: set() for name in ir.functions}
        self.enforce = False

    def address_roots(self, node):
        while node.kind in {'prefix', 'member', 'index', 'slice', 'enum_borrow'}:
            node = node.children[0]
        return set(self.roots.get(node.attrs.get('binding'), ()))

    def expr(self, node, arena_operand=False, constructor=False):
        ty = node.attrs.get('resolved', VOID)
        kind = node.kind
        if kind == 'name':
            identity = node.attrs.get('binding')
            if ty.name == 'Arena' and not arena_operand and self.enforce:
                fail(node, 'Arena may only be used as a direct mutable arena argument')
            return set(self.roots.get(identity, ()))
        if kind == 'prefix':
            if node.value == 'move' and node.children[0].attrs.get('resolved') == Ty('Arena'):
                if self.enforce: fail(node, 'Arena cannot be moved')
            roots = self.expr(node.children[0], arena_operand=arena_operand, constructor=constructor)
            return roots if rooted_type(ty) else set()
        if kind == 'call':
            name, args = self.ir.call_parts(node)
            if name == 'arena':
                if self.enforce and not constructor:
                    fail(node, 'arena must be immediately bound with try to a local Arena')
                for argument in args:
                    self.expr(argument)
                return set()
            if name in {'arena_reserve', 'arena_remaining', 'arena_reset'}:
                place = args[0].children[0]
                if self.enforce and (place.kind != 'name' or self.info[place.attrs['binding']]['type'] != Ty('Arena')):
                    fail(place, 'Arena operations require a direct local or parameter name')
                roots = self.expr(place, arena_operand=True)
                if name == 'arena_reserve':
                    self.expr(args[2])
                    return roots
                if name == 'arena_reset' and self.enforce:
                    identity = place.attrs.get('binding')
                    if node is not self.reset_statement or identity not in self.local_arenas:
                        fail(node, 'arena_reset must be a standalone call on a directly constructed local Arena')
                return set()
            fn = self.ir.functions.get(name)
            actuals = []
            for index, argument in enumerate(args):
                parameter = fn.attrs['params'][index] if fn else None
                mutable = parameter is not None and parameter.attrs['mutable']
                actual = argument.children[0] if mutable else argument
                is_arena = parameter is not None and parameter.attrs['type'] == Ty('Arena')
                if self.enforce and is_arena and actual.kind != 'name':
                    fail(argument, 'Arena arguments must name a direct local or mutable parameter')
                roots = self.expr(actual, arena_operand=is_arena)
                if mutable or (parameter is not None and parameter.attrs["type"].name == "slice"):
                    roots.update(self.address_roots(actual))
                actuals.append(roots)
                if (self.enforce and roots and (name, index) in {('buffer_push', 1), ('buffer_replace', 2)}):
                    fail(argument, 'Arena-rooted owners cannot be stored in a buffer')
                if self.enforce and fn and roots and not is_arena:
                    fail(argument, 'Rooted arguments require a checked transfer and effect summary; only mut Arena helpers are supported')
            if name == 'view':
                return actuals[0] | self.address_roots(args[0])
            if name == 'clone':
                return set()  # clone explicitly allocates in the default domain.
            if fn:
                result = set()
                indices = set(self.summaries[name])
                if ty.name == 'slice':
                    indices.update(fn.attrs.get('return_origins', ()))
                for index in indices:
                    result.update(actuals[index])
                return result if rooted_type(ty) else set()
            return set()
        roots = set()
        for child in expression_children(node):
            roots.update(self.expr(child))
        if kind == 'slice':
            roots.update(self.address_roots(node.children[0]))
        if self.enforce and kind in {'record', 'array', 'variant'} and roots:
            fail(node, 'Arena-rooted storage cannot be embedded in an aggregate')
        return roots if rooted_type(ty) else set()

    def block(self, body):
        for node in body:
            self.reset_statement = node.children[0] if node.kind == 'expr' else None
            if node.kind == 'bind':
                identity = node.attrs['binding']
                ty = node.attrs['resolved']
                init = node.children[0]
                if ty == Ty('Arena'):
                    direct = (not node.attrs.get('borrow_alias') and init.kind == 'prefix'
                              and init.value == 'try' and init.children[0].kind == 'call'
                              and init.children[0].children[0].value == 'arena')
                    if self.enforce and not direct:
                        fail(node, 'Arena must be directly constructed with try; aliases and copies are forbidden')
                    self.expr(init, constructor=direct)
                    self.local_arenas.add(identity)
                    roots = {identity}
                else:
                    roots = self.expr(init)
                    if node.attrs.get('borrow_alias') or ty.name == 'slice':
                        roots.update(self.address_roots(init))
                    if self.enforce and roots and node.attrs.get('borrow_alias'):
                        fail(node, 'Mutable aliases of arena-rooted owners are not supported')
                    if self.enforce and contains_arena(ty, self.ir.records):
                        fail(node, 'Arena cannot be stored in an error union or aggregate')
                self.roots[identity] = roots
                if self.enforce and roots:
                    self.info[identity]['arena_roots'] = sorted(roots)
                    node.attrs['arena_roots'] = sorted(roots)
            elif node.kind == 'return':
                roots = self.expr(node.children[0]) if node.children else set()
                if self.enforce and roots & self.local_arenas:
                    fail(node, 'Returned storage cannot outlive its local Arena')
                self.returned.update(roots)
            elif node.kind == 'defer':
                if self.enforce:
                    for part in walk(node.children[0]):
                        if part.attrs.get('resolved') == Ty('Arena') or self.roots.get(part.attrs.get('binding')):
                            fail(node, 'Deferred operations cannot carry Arena or arena-rooted storage')
                self.expr(node.children[0])
            elif node.kind == 'for':
                roots = self.expr(node.children[0])
                if node.attrs['mutable'] or node.attrs.get('borrow_alias'):
                    roots.update(self.address_roots(node.children[0]))
                if self.enforce and roots and (node.attrs['mutable'] or node.attrs.get('borrow_alias')):
                    fail(node, 'Mutable iteration over arena-rooted storage requires a checked borrowing summary')
            elif node.kind == 'assign':
                left, right = node.children
                self.expr(left)
                roots = self.expr(right)
                if left.attrs['resolved'].name == 'slice':
                    roots.update(self.address_roots(right))
                if self.enforce and (roots or contains_arena(left.attrs['resolved'], self.ir.records)):
                    fail(node, 'Arena-rooted storage cannot be stored or redirected')
            elif node.kind == 'destructure':
                roots = self.expr(node.children[0])
                if self.enforce and roots:
                    fail(node, 'Arena-rooted aggregates cannot be destructured')
            else:
                for child in node.children:
                    self.expr(child)
            for key in ('body', 'else'):
                self.block(node.attrs.get(key, ()))

    def function(self, function):
        self.roots = {}
        self.returned = set()
        self.local_arenas = set()
        self.reset_statement = None
        params = function.attrs['params']
        for parameter in params:
            identity = parameter.attrs['binding']
            if parameter.attrs['type'] == Ty('Arena'):
                self.roots[identity] = {identity}
                if self.enforce:
                    self.info[identity]['arena_roots'] = [identity]
        self.block(function.children)
        return {index for index, parameter in enumerate(params)
                if parameter.attrs['binding'] in self.returned}

    def run(self):
        for record in self.ir.records.values():
            for field in record.children:
                if contains_arena(field.attrs['type'], self.ir.records):
                    fail(field, 'Arena cannot be embedded in a record, enum or context')
        for function in self.ir.functions.values():
            if contains_arena(function.attrs['return'], self.ir.records):
                fail(function, 'Arena cannot be returned')
            for parameter in function.attrs['params']:
                ty = parameter.attrs['type']
                if contains_arena(ty, self.ir.records) and (ty != Ty('Arena') or not parameter.attrs['mutable']):
                    fail(parameter, 'Arena parameters must be direct mutable borrows')
            for node in walk(function):
                for key in ('resolved', 'type'):
                    ty = node.attrs.get(key)
                    if isinstance(ty, Ty) and ty != Ty('Arena') and contains_arena(ty, self.ir.records):
                        # Only the intrinsic's transient !Arena is permitted.
                        if not (node.kind == 'call' and node.children[0].value == 'arena'):
                            fail(node, 'Arena cannot be embedded in another value')
        changed = True
        while changed:
            changed = False
            for name, function in self.ir.functions.items():
                found = self.function(function)
                if not found <= self.summaries[name]:
                    self.summaries[name].update(found)
                    changed = True
        self.enforce = True
        for name, function in self.ir.functions.items():
            self.function(function)
            if self.summaries[name]:
                function.attrs['arena_return_params'] = sorted(self.summaries[name])


def analyze_arena_provenance(ir):
    # Declaration-only Arena use must also enter validation. Domain-free IR
    # receives no new metadata and keeps its existing lowering path.
    types = [field.attrs['type'] for record in ir.records.values() for field in record.children]
    for function in ir.functions.values():
        types.append(function.attrs['return'])
        types.extend(p.attrs['type'] for p in function.attrs['params'])
        for node in walk(function):
            types.extend(ty for key in ('resolved', 'type')
                         if isinstance((ty := node.attrs.get(key)), Ty))
    if not any(contains_arena(ty, {}) for ty in types) and not any(
            node.kind == 'call' and node.children[0].value in ARENA_INTRINSICS
            for function in ir.functions.values() for node in walk(function)):
        return
    ArenaProvenance(ir).run()


class ArenaCleanupVerifier:
    """Replay emitted drops and lexical owner cleanup after last-use insertion."""
    def __init__(self, ir):
        self.ir = ir
        self.info = ir.binding_info

    def invalidate(self, identity, active, node):
        for owner in active - {identity}:
            if identity in self.info[owner].get('arena_roots', ()):
                fail(node, 'Arena invalidation precedes cleanup of dependent storage')

    def release(self, identity, active, node):
        if identity in active and self.info[identity]['type'] == Ty('Arena'):
            self.invalidate(identity, active, node)
        active.discard(identity)

    def cleanup(self, identities, active, node):
        # Arena-backed locals must follow their arena in registration order.
        # Reverse registration therefore discharges children before backing slabs.
        for identity in sorted(identities, reverse=True):
            self.release(identity, active, node)

    def expression(self, node, active):
        if node.kind == 'prefix' and node.value == 'move':
            self.expression(node.children[0], active)
            # Keep moved-from obligations until their explicit scheduled drop.
            # This conservative state also covers conditionally executed moves
            # in catch/short-circuit operands without guessing which path ran.
            return
        for child in expression_children(node):
            self.expression(child, active)
        if node.kind == 'prefix' and node.value == 'try':
            # The error edge cleans every outstanding owner. Do not mutate the
            # success-edge state or claim the scheduled drop has already run.
            self.cleanup(active.copy(), active.copy(), node)
        if node.kind == 'call' and node.children[0].value == 'arena_reset':
            identity = node.children[1].children[0].attrs['binding']
            self.invalidate(identity, active, node)

    def block(self, body, active, parameters=(), loop_outer=None):
        local = set(parameters)
        for node in body:
            if node.kind == 'drop':
                self.release(node.attrs['binding'], active, node)
                continue
            for child in node.children:
                self.expression(child, active)
            if node.kind == 'bind' and not node.attrs.get('borrow_alias') and owns(node.attrs['resolved'], self.ir.records):
                identity = node.attrs['binding']
                for root in self.info[identity].get('arena_roots', ()):
                    if root != identity and root >= identity:
                        fail(node, 'Arena dependencies must precede their owners in cleanup registration order')
                active.add(identity)
                local.add(identity)
            elif node.kind == 'destructure':
                for binding in node.attrs['bindings']:
                    if owns(binding.attrs['resolved'], self.ir.records):
                        identity = binding.attrs['binding']
                        active.add(identity)
                        local.add(identity)
            if node.kind == 'return':
                self.cleanup(active.copy(), active.copy(), node)
                return False
            if node.kind in {'break', 'continue'}:
                exited = active - (loop_outer or set())
                self.cleanup(exited, active, node)
                return False
            if node.kind == 'if':
                yes, no = active.copy(), active.copy()
                yes_falls = self.block(node.attrs['body'], yes, loop_outer=loop_outer)
                no_falls = self.block(node.attrs['else'], no, loop_outer=loop_outer)
                active.clear()
                if yes_falls: active.update(yes)
                if no_falls: active.update(no)
                if not (yes_falls or no_falls): return False
            elif node.kind in {'for', 'while'}:
                after = active.copy()
                self.block(node.attrs['body'], after, loop_outer=active.copy())
                active.update(after)
            elif node.kind == 'with':
                if not self.block(node.attrs['body'], active, loop_outer=loop_outer):
                    return False
        if body:
            self.cleanup(local, active, body[-1])
        return True

    def run(self):
        for fn in self.ir.functions.values():
            params = {p.attrs['binding'] for p in fn.attrs['params']
                      if not p.attrs['mutable'] and owns(p.attrs['type'], self.ir.records)}
            self.block(fn.children, params.copy(), params)


def verify_arena_cleanup(ir):
    if any('arena_roots' in info for info in ir.binding_info.values()):
        ArenaCleanupVerifier(ir).run()
