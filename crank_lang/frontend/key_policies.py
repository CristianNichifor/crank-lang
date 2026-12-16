"""Nominal, statically bound key policies; no runtime function values."""
from crank_lang.frontend.frontend import BOOL, VOID, Fault, Node, Ty, expression_children, type_operand, NUMERIC_INTRINSICS

INTRINSICS = frozenset({'key_hash', 'key_equal', 'key_policy_check'})
PURE_INTRINSICS = frozenset({'assert', 'assert_eq', 'fail', 'sqrt', 'load_le', 'f64_to_bits', 'f32_to_bits', 'f64_from_bits', 'f32_from_bits', 'view'}) | NUMERIC_INTRINSICS


def parse_declaration(parser, token):
    name = parser.ident()
    parser.expect('(')
    key = parser.typ()
    parser.expect(')')
    parser.expect('{')
    functions = {}
    while parser.t.text != '}' and parser.t.kind != 'eof':
        member = parser.ident()
        if member.text not in {'hash', 'equal'} or member.text in functions:
            raise Fault('E184', 'A key policy declares hash and equal exactly once', member)
        parser.expect(':')
        function = parser.ident().text
        if parser.accept('.'): function += '.' + parser.ident().text
        functions[member.text] = function
        parser.accept(','); parser.accept(';')
    parser.expect('}')
    if set(functions) != {'hash', 'equal'}:
        raise Fault('E184', 'A key policy requires hash and equal functions', name)
    return Node('type', token, name.text, [], {'key_policy_type': key,
                 'key_policy_hash': functions['hash'], 'key_policy_equal': functions['equal']})


def validate_declarations(checker):
    """Called after module resolution and concrete generic-data elaboration."""
    for policy in checker.records.values():
        key = policy.attrs.get('key_policy_type')
        if key is None:
            continue
        try:
            checker.valid_type(key, policy)
            kind = checker.buffer_element_kind(key, site=policy)
            if kind not in {'copy', 'owning'}:
                checker.fail('E184', 'Key policies require a concrete storable key type', policy)
            modes = set()
            for operation, count, result in (('hash', 1, Ty('u64')), ('equal', 2, BOOL)):
                name = policy.attrs['key_policy_' + operation]
                function = checker.functions.get(name)
                if function is None:
                    checker.fail('E184', f'Unknown key-policy function {name}', policy)
                parameters = function.attrs['params']
                if (len(parameters) != count or function.attrs['return'] != result
                        or function.attrs.get('using') or any(
                            p.attrs['type'] != key or p.attrs.get('mutable') or p.attrs.get('comptime')
                            for p in parameters)):
                    checker.fail('E184', f'Key policy {operation} requires {count} immutable {key} parameter(s) and returns {result}', policy)
                mode = all(p.attrs.get('readonly') for p in parameters)
                if any(p.attrs.get('readonly') for p in parameters) != mode:
                    checker.fail('E184', 'Key-policy operands must use the same borrowing mode', policy)
                modes.add(mode)
                if kind == 'owning' and not mode:
                    checker.fail('E184', 'Owning key policies require ref parameters', policy)
            if len(modes) != 1:
                checker.fail('E184', 'Hash and equality must use the same borrowing mode', policy)
            policy.attrs['key_policy_readonly'] = modes.pop()
        except Fault as error:
            checker.diagnostics.append(error.diagnostic)


def concrete_policy(records, policy_type, key_type, node):
    policy = records.get(policy_type.name)
    if policy is None or 'key_policy_type' not in policy.attrs:
        raise Fault('E184', f'{policy_type} is not a registered key policy', node.token)
    if policy.attrs['key_policy_type'] != key_type:
        raise Fault('E184', f'Key policy {policy_type} expects {policy.attrs["key_policy_type"]}, found {key_type}', node.token)
    return policy


def type_argument(checker, node):
    ty = node.attrs.get('comptime_type', type_operand(node))
    checker.data.check_argument(ty, checker.generics, node)
    ty = checker.resolve_data_type(ty, node)
    checker.valid_type(ty, node)
    node.attrs['comptime_type'] = ty
    return ty


def dependent_type(ty, parameters):
    return ty.name in parameters or (ty.elem is not None and dependent_type(ty.elem, parameters)) or any(dependent_type(x, parameters) for x in ty.args)


def check_call(checker, node, name, arguments):
    count = {'key_hash': 2, 'key_equal': 3, 'key_policy_check': 2}[name]
    if len(arguments) != count:
        checker.fail('E108', f'{name} expects {count} arguments', node)
    policy_type = type_argument(checker, arguments[0])
    policy = checker.records.get(policy_type.name)
    dependent = policy_type.name in checker.generics
    if not dependent and (policy is None or 'key_policy_type' not in policy.attrs):
        checker.fail('E184', f'{policy_type} is not a registered key policy', arguments[0])
    if name == 'key_policy_check':
        key_type = type_argument(checker, arguments[1])
        if not dependent and not dependent_type(key_type, checker.generics):
            concrete_policy(checker.records, policy_type, key_type, node)
        result = BOOL
    else:
        key_type = checker.expr(arguments[1], projection_base=True) if dependent else policy.attrs['key_policy_type']
        for argument in arguments[1:]:
            checker.expect_type(key_type, checker.expr(argument, projection_base=True), argument)
            if not dependent and policy.attrs.get('key_policy_readonly') and checker.owns_value(key_type):
                checker.borrow_place(argument)
        result = Ty('u64') if name == 'key_hash' else BOOL
    node.attrs.update(key_policy_operation=name, key_policy_operand=policy_type,
                      key_policy_argument=key_type)
    return result


def lower_call(node, records):
    """Run after substitution, before normal call specialization/rechecking."""
    operation = node.attrs.get('key_policy_operation')
    if operation is None:
        return
    policy = concrete_policy(records, node.attrs['key_policy_operand'],
                             node.attrs['key_policy_argument'], node)
    if operation == 'key_policy_check':
        node.kind = 'literal'
        node.value = True
        node.children = []
        node.attrs = {'resolved': BOOL}
        return
    else:
        name = policy.attrs['key_policy_hash' if operation == 'key_hash' else 'key_policy_equal']
        # The erased type operand has no evaluation. Runtime operands keep their
        # original order and occur exactly once in the resulting ordinary call.
        node.children = [Node('name', node.token, name), *node.children[2:]]
        node.attrs['callee'] = name
    for attribute in ('key_policy_operation', 'key_policy_operand', 'key_policy_argument'):
        node.attrs.pop(attribute, None)


def validate_effects(ir):
    """Reject non-stateless operations in each concrete policy call graph.

    This is an effect restriction, not a proof of termination, absence of traps,
    or the mathematical equality/hash laws required by the map contract.
    """
    pending = []
    for policy in ir.records.values():
        if 'key_policy_type' in policy.attrs:
            pending.extend((policy.attrs['key_policy_hash'], policy.attrs['key_policy_equal']))
    if not pending: return
    from crank_lang.semantics.drop_calls import DropCalls
    check_calls(ir, pending, DropCalls(ir), set())


def allowed_calls(ir, names):
    """Those of the functions names that a key policy may call."""
    from crank_lang.semantics.drop_calls import DropCalls
    drops, clean, allowed = DropCalls(ir), set(), set()
    for name in names:
        seen = set(clean)
        try: check_calls(ir, [name], drops, seen)
        except Fault: continue
        clean = seen
        allowed.add(name)
    return allowed


def check_calls(ir, pending, drops, seen):
    """Refuse an operation that a key policy may not do in the functions pending, or in what they call.

    seen holds the functions that need no visit, and gets those of this one."""
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        if name in ir.imported:
            if not ir.imported[name].key_policy: raise Fault('E185', f'Key-policy call graph cannot use {name}', ir.program.token)
            continue
        function = ir.functions.get(name)
        if function is None:
            raise Fault('E185', f'Key-policy function {name} has no checked body', ir.program.token)
        from crank_lang.semantics.native_callback_effects import require_native_callback_free
        try:
            require_native_callback_free(ir, name)
        except ValueError as error:
            raise Fault('E185', str(error), function.token) from None
        if function.attrs.get('using'):
            raise Fault('E185', 'Key-policy helpers cannot use capabilities', function.token)
        pending.extend(drops.of_function(function))
        nodes = list(function.children)
        while nodes:
            node = nodes.pop()
            if node.kind == 'with':
                raise Fault('E185', 'Key policies cannot introduce capability scopes', node.token)
            if node.kind == 'call':
                callee, _ = ir.call_parts(node)
                if callee in ir.functions:
                    pending.append(callee)
                elif callee not in PURE_INTRINSICS:
                    raise Fault('E185', f'Key-policy call graph cannot use {callee}', node.token)
                nodes.extend(expression_children(node))
            else:
                nodes.extend(node.children)
                if 'fields' in node.attrs: nodes.extend(node.attrs['fields'].values())
            for attribute in ('body', 'else', 'arms'):
                if attribute in node.attrs: nodes.extend(node.attrs[attribute])
