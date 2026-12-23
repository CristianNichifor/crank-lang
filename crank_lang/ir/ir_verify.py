"""Structural invariants for the concrete IR at the emission boundary.

This pass validates representation contracts, not source ownership or lifetime
soundness. Those remain the responsibility of ownership/origins/provenance.
"""
from crank_lang.frontend.c_interop import pointer_converts
from crank_lang.frontend.frontend import ALLOCATOR_FORMS, ENV_POINTER, validate_native_provider_declaration, validate_foreign_declaration, Fault, Ty, TYPES, expression_children, mentions_ref, borrowed_type
from crank_lang.frontend.frontend import (BOOL, VOID, CONSTANT_OPERATORS, LANGUAGE_INTEGERS,
                                          NUMBERS, time_assignment, time_arithmetic)
from crank_lang.semantics.ownership import owns


class IRInvariantError(Fault):
    def __init__(self, message, node):
        self.node = node
        super().__init__('I001', 'Compiler IR invariant: ' + message, node.token)


def addressable(node):
    """Synthetic lengths are values; actual fields/elements retain storage."""
    if node.kind == 'deref':
        return node.children[0].attrs.get('resolved', Ty('void')).name == 'ref'
    if node.kind == 'name':
        return 'binding' in node.attrs or node.value == 'context'
    if node.kind == 'member':
        base = node.children[0]
        if node.value == 'len' and base.attrs.get('resolved', Ty('void')).name in {'array', 'buffer', 'slice', 'str'}:
            return False
        return addressable(base)
    if node.kind in {'index', 'enum_borrow'}:
        return addressable(node.children[0])
    return False


def operands(node):
    """expression_children as a sequence, without a generator for plain nodes."""
    if node.kind == 'call':
        return expression_children(node)
    fields = node.attrs.get('fields')
    return [*node.children, *fields.values()] if fields else node.children


# Ty is frozen, so the types every node is compared with are built once.
_NATIVE_ALLOCATOR = Ty('NativeAllocator')
_ALLOCATOR = Ty('Allocator')


class _Context(tuple):
    """(deferred, capability, unsafe_depth) to restore; no IR value has this class."""
    __slots__ = ()


def _binding_scope(fn, fail):
    """Declarations are visible only after initialization and inside their block."""
    visible = {p.attrs["binding"] for p in fn.attrs["params"]}

    def block(body, iterator=None):
        introduced = set()
        if iterator is not None:
            introduced.add(iterator.attrs["binding"])
            visible.update(introduced)
        for statement in body:
            pending = [statement]
            while pending:
                node = pending.pop()
                if node.kind in {"name", "drop"} and node.value != "context":
                    if node.attrs.get("binding") not in visible:
                        fail("binding is outside its lexical scope or used before initialization", node)
                pending.extend(reversed(operands(node)))
            if "body" in statement.attrs:
                block(statement.attrs["body"], statement if statement.kind == "for" else None)
            if "else" in statement.attrs:
                block(statement.attrs["else"])
            if statement.kind == "bind":
                identity = statement.attrs["binding"]
                introduced.add(identity)
                visible.add(identity)
            elif statement.kind == "destructure":
                for binding in statement.attrs["bindings"]:
                    identity = binding.attrs["binding"]
                    introduced.add(identity)
                    visible.add(identity)
        visible.difference_update(introduced)

    block(fn.children)


def _value_contract(node, result, ir, fail):
    """Check concrete data flow, including implicit success and slice conversions."""
    from crank_lang.ir.pass_verify import _argument_type

    kind, op = node.kind, node.value
    ty = node.attrs.get("resolved")
    children = node.children

    def operand(index):
        if index >= len(children) or not isinstance(children[index].attrs.get("resolved"), Ty):
            fail(f"{kind} has an untyped or missing operand", node)
        return children[index].attrs["resolved"]

    def expect(want, got):
        if not isinstance(want, Ty) or not _argument_type(want, got):
            fail(f"{kind} operand has type {got}, expected {want}", node)

    def exact(want):
        if ty != want:
            fail(f"{kind} result has type {ty}, expected {want}", node)

    if kind == "cast":
        exact(node.attrs.get("type"))
    elif kind == "literal" and type(op) is bool:
        exact(BOOL)
    elif kind == "return":
        if len(children) > 1:
            fail("return has multiple values", node)
        expect(result, operand(0) if children else VOID)
    elif kind == "bind":
        expect(ty, operand(0))
    elif kind == "assign":
        left = operand(0)
        expect(time_assignment(op, left) or left, operand(1))
    elif kind in {"if", "while"}:
        expect(BOOL, operand(0))
    elif kind == "record":
        declaration = ir.records.get(ty.name) or ir.contexts.get(ty.name)
        fields = node.attrs.get("fields", {})
        if declaration is None or fields.keys() != {field.value for field in declaration.children}:
            fail("record initializer disagrees with its fields", node)
        for field in declaration.children:
            expect(field.attrs["type"], fields[field.value].attrs.get("resolved"))
    elif kind == "member":
        base = operand(0)
        if op == "len" and base.name in {"array", "slice", "buffer", "str"}:
            exact(Ty("usize"))
        else:
            declaration = ir.records.get(base.name) or ir.contexts.get(base.name)
            field = declaration and next((f for f in declaration.children if f.value == op), None)
            if not field:
                fail("member has no declared field", node)
            exact(field.attrs["type"])
    elif kind == "variant":
        tag = node.attrs.get("tag")
        enum = ir.records.get(ty.name) if isinstance(ty, Ty) else None
        if not enum or enum.kind != "enum" or type(tag) is not int or not 1 <= tag <= len(enum.children):
            fail("variant has no declared tag", node)
        payload = enum.children[tag - 1].attrs["type"]
        if len(children) != int(payload != VOID):
            fail("variant payload arity mismatch", node)
        if children:
            expect(payload, operand(0))
    elif kind == "array":
        if ty.name != "array" or len(children) != ty.size and not (node.attrs.get("filled") and len(children) == 1):
            fail("array initializer disagrees with its extent", node)
        for index in range(len(children)):
            expect(ty.elem, operand(index))
    elif kind in {"index", "slice"}:
        base = operand(0)
        if base.name not in {"array", "slice", "buffer"} or len(children) != (2 if kind == "index" else 3):
            fail(f"invalid {kind} operands", node)
        for index in range(1, len(children)):
            if operand(index).name not in LANGUAGE_INTEGERS:
                fail(f"noninteger {kind} bound", node)
        exact(base.elem if kind == "index" else Ty("slice", base.elem))
    elif kind == "prefix" and op != "mut":
        source = operand(0)
        if op == "try":
            if source.name != "error":
                fail("try requires an error union", node)
            exact(source.elem)
        elif op == "ref":
            exact(Ty("ref", source))
        elif op == "!":
            expect(BOOL, source)
            exact(BOOL)
        elif op == "move":
            exact(source)
        else:
            if op not in {"-", "~"} or source.name not in (LANGUAGE_INTEGERS if op == "~" else NUMBERS):
                fail("invalid unary operand", node)
            exact(source)
    elif kind == "binary":
        left, right = operand(0), operand(1)
        if op == "catch":
            if left.name != "error":
                fail("catch requires an error union", node)
            expect(left.elem, right)
            exact(left.elem)
        elif op in {"and", "or"}:
            expect(BOOL, left)
            expect(BOOL, right)
            exact(BOOL)
        elif op in {"==", "!="}:
            storage = {"array", "slice", "buffer"}
            if left.name in storage and right.name in storage:
                expect(left.elem, right.elem)
            else:
                expect(left, right)
            exact(BOOL)
        elif (timed := time_arithmetic(op, left, right)) is not None:
            exact(timed)
        else:
            expect(left, right)
            ordering = op in {"<", "<=", ">", ">="}
            if not ordering and op not in CONSTANT_OPERATORS:
                fail("unknown binary operator", node)
            integers = op in {"&", "|", "^", "<<", ">>", "%"}
            if left.name not in (LANGUAGE_INTEGERS if integers else NUMBERS):
                fail("invalid arithmetic operand", node)
            exact(BOOL if ordering else left)


def verify_ir(ir):
    from crank_lang.ir.pass_verify import enabled
    check_values = enabled()

    def fail(message, node):
        raise IRInvariantError(message, node)

    concrete_types = set()
    concrete_objects = {}
    def concrete(ty, node):
        # A verified type passed every check below; identity avoids rehashing.
        if type(ty) is Ty:
            if concrete_objects.get(id(ty)) is ty:
                return
            if ty in concrete_types:
                concrete_objects[id(ty)] = ty
                return
        if not isinstance(ty, Ty):
            fail('missing concrete runtime type', node)
        # Compiler-generated dispatch holds the receiver in the first
        # environment word. Its typed result may return a loan of that receiver.
        dispatch_ref = (ty.name == 'fn' and ty.size is None and ty.args
                        and ty.args[0] == Ty(ENV_POINTER) and borrowed_type(ty.elem)
                        and not any(mentions_ref(arg) for arg in ty.args))
        if mentions_ref(ty) and not dispatch_ref:
            target = ty.elem if ty.name == 'ref' else ty.elem.elem if borrowed_type(ty) else None
            if target is None or mentions_ref(target) or target.name in {'slice', 'error'}:
                fail('nested or stored borrowed-result type', node)
        if ty.name == 'fn' and ty.size is None:
            for part in (ty.elem, *ty.args):
                concrete(part, node)
            concrete_types.add(ty)
            concrete_objects[id(ty)] = ty
            return
        if ty.name in ('Ptr', 'MutPtr', 'NullablePtr', 'NullableMutPtr', 'CFn') and ty.args:
            # A raw or C function pointer is one machine word at the C boundary.
            concrete_types.add(ty)
            concrete_objects[id(ty)] = ty
            return
        if ty.args or ty.name == 'Type':
            fail('unlowered compile-time type ' + str(ty), node)
        if ty.name in {'array', 'slice', 'buffer', 'error', 'ref'}:
            concrete(ty.elem, node)
            if ty.name == 'array' and (type(ty.size) is not int or ty.size < 0):
                fail('nonconcrete array length', node)
        elif ty.name not in TYPES and ty.name not in ir.records and ty.name not in ir.contexts:
            fail('unknown concrete type ' + str(ty), node)
        concrete_types.add(ty)
        concrete_objects[id(ty)] = ty

    for record in ir.records.values():
        for field in record.children:
            ty = field.attrs.get("type")
            if mentions_ref(ty):
                from crank_lang.frontend.frontend import dyn_loan_result
                owner = ir.records.get(record.value.removesuffix("$table"))
                if not (owner and owner.attrs.get("dyn_methods") and record.value.startswith(("dyn$", "mutdyn$"))
                        and field.value.startswith("code") and ty.name == "fn" and ty.size is None
                        and ty.args[:1] == (Ty(ENV_POINTER),) and dyn_loan_result(ty.elem)):
                    fail('stored borrowed-result field', field)
            concrete(field.attrs.get('type'), field)

    foreign_symbols = {}
    c_records = {name: record for name, record in ir.records.items() if getattr(record, "attrs", {}).get("c_layout")}
    for name, fn in ir.foreign_functions.items():
        try:
            validate_foreign_declaration(fn, c_records)
        except Fault:
            fail('invalid foreign declaration', fn)
        if name != fn.value or (name in ir.functions and not fn.attrs.get('callback')):
            fail('foreign identity collides with guest function', fn)
        signature = (tuple((p.attrs['type'], bool(p.attrs.get('mutable')),
                            bool(p.attrs.get('readonly')))
                           for p in fn.attrs['params']), fn.attrs['return'])
        symbol = fn.attrs['c_symbol']
        if symbol in foreign_symbols and foreign_symbols[symbol] != signature:
            fail('conflicting foreign symbol signatures', fn)
        foreign_symbols[symbol] = signature
    for name, provider in ir.native_providers.items():
        validate_native_provider_declaration(provider)
        if name != provider.value or name in ir.functions or name in ir.foreign_functions:
            fail('native provider identity collision', provider)
        symbol = provider.attrs['c_symbol']
        if symbol in foreign_symbols: fail('provider symbol collides with foreign function', provider)
    def contains_native(ty):
        return isinstance(ty, Ty) and (ty.name == 'NativeAllocator' or (ty.elem is not None and contains_native(ty.elem)) or any(contains_native(t) for t in ty.args))
    for record in ir.records.values():
        for field in record.children:
            if contains_native(field.attrs['type']): fail('stored native authority', field)
    for fn in ir.functions.values():
        native_arguments, native_constructors = set(), set()
        if contains_native(fn.attrs.get('return')): fail('returned native authority', fn)
        for param in fn.attrs['params']:
            if contains_native(param.attrs['type']) and (param.attrs['type'] != _NATIVE_ALLOCATOR or not param.attrs.get('mutable')):
                fail('native authority requires a direct mutable parameter', param)
        def native_check(node, deferred, parts):
            if node.kind == 'bind' and node.attrs.get('resolved') == _ALLOCATOR:
                init = node.children[0]
                if node.attrs.get('borrow_alias') or init.kind != 'call' or init.children[0].value != 'allocator_of':
                    fail('a local allocator has no owner', node)
            if node.kind == 'bind' and contains_native(node.attrs.get('resolved')):
                init = node.children[0]
                valid = (node.attrs['resolved'] == _NATIVE_ALLOCATOR and node.attrs.get('mutable') and not node.attrs.get('borrow_alias')
                         and init.kind == 'prefix' and init.value == 'try' and init.children[0].kind == 'call'
                         and init.children[0].children[0].value == 'native_allocator')
                if not valid: fail('native authority must be directly constructed into a mutable local', node)
                native_constructors.add(id(init.children[0]))
            if parts is not None:
                name, args = parts
                target = ir.functions.get(name)
                for index, arg in enumerate(args):
                    if arg.kind == 'prefix' and arg.value == 'mut' and arg.children[0].attrs.get('resolved') == _NATIVE_ALLOCATOR:
                        if deferred: fail('deferred native authority', arg)
                        valid = name in {*ALLOCATOR_FORMS.values(), 'allocator_byte_builder_with_capacity', 'allocator_read_stdin', 'allocator_read_file', 'os.args', 'os.env'} and index == 0
                        if target and index < len(target.attrs['params']):
                            param = target.attrs['params'][index]
                            valid = param.attrs.get('mutable') and param.attrs['type'] in {Ty('NativeAllocator'), Ty('Allocator')}
                        if not valid or arg.children[0].kind != 'name': fail('invalid native authority operand', arg)
                        native_arguments.add(id(arg.children[0]))
        declared = set()
        borrowed = set()
        def declaration(node, ty):
            identity = node.attrs.get('binding')
            if identity not in ir.binding_info:
                fail('declaration has no binding metadata', node)
            info = ir.binding_info[identity]
            if info['name'] != node.value or info['type'] != ty or identity in declared:
                fail('declaration disagrees with binding metadata', node)
            concrete(ty, node)
            declared.add(identity)
        def collect(body):
            for node in body:
                if node.kind == 'bind':
                    if borrowed_type(node.attrs['resolved']) and node.attrs.get('mutable'): fail('mutable borrowed descriptor', node)
                    declaration(node, node.attrs.get('resolved'))
                    if node.attrs.get('borrow_alias'): borrowed.add(node.attrs['binding'])
                elif node.kind == 'destructure':
                    for binding in node.attrs['bindings']: declaration(binding, binding.attrs.get('resolved'))
                elif node.kind == 'for':
                    source_type = node.children[0].attrs['resolved']
                    if source_type.name == 'slice' and owns(source_type.elem, ir.records) and node.attrs.get('mutable'): fail('mutable iteration over owning slice', node)
                    declaration(node, node.children[0].attrs['resolved'].elem)
                    if node.attrs.get('borrow_alias') or node.attrs.get('mutable'):
                        borrowed.add(node.attrs['binding'])
                attrs = node.attrs
                if 'body' in attrs: collect(attrs['body'])
                if 'else' in attrs: collect(attrs['else'])
        def signature_and_declarations():
            concrete(fn.attrs.get('return'), fn)
            for p in fn.attrs['params']:
                if p.attrs.get('comptime'):
                    fail('compile-time parameter survived lowering', p)
                if p.attrs['type'].name == 'slice' and owns(p.attrs['type'].elem, ir.records) and p.attrs.get('mutable'): fail('mutable view of owning elements', p)
                if borrowed_type(p.attrs['type']) and p.attrs.get('mutable'): fail('mutable borrowed descriptor', p)
                if p.attrs.get('mutable') and p.attrs.get('readonly'):
                    fail('parameter has conflicting borrow modes', p)
                declaration(p, p.attrs.get('type'))
                if p.attrs.get('mutable') or p.attrs.get('readonly'):
                    borrowed.add(p.attrs['binding'])
            collect(fn.children)

        def readonly_owner_projection(node):
            if node.kind == 'index':
                source = node.children[0].attrs.get('resolved')
                if source is not None and source.name == 'slice' and owns(source.elem, ir.records):
                    return True
            return node.kind in {'member', 'index', 'deref', 'enum_borrow'} and readonly_owner_projection(node.children[0])

        def visit(node, capability, unsafe_depth, parts):
            """Check one node; the walk below supplies its lexical context and call parts."""
            kind, attrs = node.kind, node.attrs
            if kind == 'name':
                resolved = attrs.get('resolved')
                # A plain Ty with another string name cannot equal NativeAllocator;
                # anything else keeps the full comparison.
                if type(resolved) is Ty:
                    name = resolved.name
                    native = (type(name) is not str or name == 'NativeAllocator') and resolved == _NATIVE_ALLOCATOR
                else:
                    native = resolved == _NATIVE_ALLOCATOR
                if native and id(node) not in native_arguments:
                    fail('native authority escaped a direct mutable argument', node)
            elif kind == 'assign':
                if readonly_owner_projection(node.children[0]):
                    fail('write through an owning-element view', node)
            elif kind == 'prefix':
                if node.value == 'mut' and readonly_owner_projection(node.children[0]):
                    fail('mutable borrow through an owning-element view', node)
            if 'resolved' in attrs:
                ty = attrs['resolved']
                # concrete() returns at once for a type object it already passed.
                if type(ty) is not Ty or concrete_objects.get(id(ty)) is not ty:
                    concrete(ty, node)
            elif kind in {'literal', 'name', 'member', 'index', 'slice', 'cast', 'binary', 'call', 'array', 'record', 'enum_is', 'enum_take', 'enum_borrow'}:
                fail('value has no resolved type', node)
            if check_values:
                _value_contract(node, fn.attrs["return"], ir, fail)
            if kind in {'name', 'drop'}:
                identity = attrs.get('binding')
                if kind == 'name' and node.value == 'context':
                    if (capability is None or capability not in ir.contexts or identity is not None
                            or attrs.get('resolved') != Ty(capability)):
                        fail('implicit context disagrees with active capability storage', node)
                else:
                    if identity not in declared:
                        fail('reference has no declaration in this function', node)
                    info = ir.binding_info[identity]
                    ty = attrs.get('type') if kind == 'drop' else attrs.get('resolved')
                    known = info['type']
                    # One plain Ty object equals itself; any other pair is compared in full.
                    if info['name'] != node.value or (known is not ty or type(ty) is not Ty) and known != ty:
                        fail('reference disagrees with binding metadata', node)
                    if kind == 'drop' and (identity in borrowed or not owns(ty, ir.records)):
                        fail('cleanup targets borrowed or nonowning storage', node)
            elif kind == 'index' and 'proof' in attrs:
                # An unchecked index names its proof; slab-brand is the only one
                # carried in IR (range and fixed-array proofs stay in the backend).
                base, index = node.children
                source = base.attrs.get('resolved')
                if (attrs['proof'] != 'slab-brand' or source is None or source.name != 'buffer' or source.size != 'slab'
                        or index.kind != 'cast' or not index.attrs.get('id_index')
                        or index.children[0].attrs.get('resolved') != Ty('u32', source.elem, 'id')):
                    fail('unchecked index without a recognised proof', node)
            elif kind == 'deref':
                source = node.children[0].attrs.get('resolved')
                if source is None or source.name != 'ref' or source.elem != node.attrs.get('resolved') or not node.attrs.get('borrowed_projection'):
                    fail('invalid borrowed-result dereference', node)
            if parts is not None:
                name, args = parts
                target = ir.functions.get(name) or ir.foreign_functions.get(name)
                if name == 'native_allocator':
                    if not unsafe_depth or id(node) not in native_constructors:
                        fail('native constructor requires lexical unsafe and immediate try binding', node)
                    if len(args) != 1 or args[0].kind != 'name' or args[0].value not in ir.native_providers:
                        fail('native constructor has no declared descriptor', node)
                    result = node.attrs['resolved']
                    if (node.attrs.get('native_provider_symbol') != ir.native_providers[args[0].value].attrs['c_symbol']
                            or result.name != 'error' or result.elem != Ty('NativeAllocator')):
                        fail('native constructor descriptor or result mismatch', node)
                if name in ir.foreign_functions:
                    if not unsafe_depth: fail('foreign call outside lexical unsafe scope', node)
                    if node.attrs.get('resolved') != target.attrs['return']:
                        fail('foreign call result type mismatch', node)
                    actuals = [a.children[0] if a.kind == 'prefix' and a.value == 'mut' else a
                               for a in args]
                    for actual, parameter in zip(actuals, target.attrs['params']):
                        got, want = actual.attrs.get('resolved'), parameter.attrs['type']
                        byte_slice = Ty('slice', Ty('u8'))
                        byte_storage = (got is not None and got.name in {'array', 'buffer', 'slice'}
                                        and got.elem == want.elem)
                        if got != want and not (want.name == 'slice' and byte_storage) and not pointer_converts(want, got):
                            fail('foreign call operand type mismatch', actual)
                if target:
                    params = target.attrs['params']
                    if len(args) != len(params): fail('resolved call arity mismatch', node)
                    for index, (arg, p) in enumerate(zip(args, params)):
                        mut = arg.kind == 'prefix' and arg.value == 'mut'
                        if mut != bool(p.attrs.get('mutable')):
                            fail('resolved call mutable operand mismatch', arg)
                        actual = arg.children[0] if mut else arg
                        # A c.mut_slice_from view is a descriptor of C memory, not guest storage.
                        if mut and not addressable(actual) and not actual.attrs.get('raw_mutable') and not (actual.kind == 'slice' and p.attrs['type'].name == 'slice' and addressable(actual.children[0])):
                            fail('mutable operand has no addressable storage', arg)
                        if p.attrs.get('readonly') and owns(p.attrs['type'], ir.records) and not addressable(actual):
                            fail('owning readonly operand has no addressable storage', arg)
                        want, got = p.attrs['type'], actual.attrs.get('resolved')
                        if (mut or p.attrs.get('readonly') and addressable(actual)) and want.name != 'slice' and want != got:
                            injection = node.attrs.get('allocator_injections', {}).get(index)
                            if not (mut and want == Ty('Allocator') and got in {Ty('Arena'), Ty('NativeAllocator'), Ty('Allocator'), Ty('SystemAllocator')} and injection == got):
                                fail('borrowed operand storage type disagrees with parameter', arg)

        # Native-authority failures precede every other failure of this function,
        # so the remaining checks run first with their first failure deferred.
        # One preorder walk then performs native and node checks together. Its
        # lexical context lives in three locals; a _Context entry restores them
        # where a defer, with or unsafe statement changed them, so the stack
        # holds bare nodes and no tuple is built per node.
        try:
            signature_and_declarations()
        except Exception as error:
            pending_error = error
        else:
            pending_error = None
        visiting = pending_error is None
        deferred, capability, unsafe_depth = False, fn.attrs.get('using'), 0
        stack = list(reversed(fn.children))
        while stack:
            node = stack.pop()
            if node.__class__ is _Context:
                deferred, capability, unsafe_depth = node
                continue
            kind = node.kind
            if kind == 'call':
                parts = ir.call_parts(node)
                native_check(node, deferred, parts)
            else:
                parts = None
                # native_check inspects only bindings and calls.
                if kind == 'bind':
                    native_check(node, deferred, None)
            if visiting:
                try:
                    visit(node, capability, unsafe_depth, parts)
                except Exception as error:
                    pending_error, visiting = error, False
            attrs = node.attrs
            # Visit order is operands, body, else, then what follows the node.
            if kind == 'defer' or 'body' in attrs or 'else' in attrs:
                inner = deferred or kind == 'defer'
                scoped = 'body' in attrs and kind in ('with', 'unsafe')
                if scoped or inner is not deferred:
                    stack.append(_Context((deferred, capability, unsafe_depth)))
                if 'else' in attrs:
                    stack.extend(reversed(attrs['else']))
                if scoped:
                    stack.append(_Context((inner, capability, unsafe_depth)))
                    stack.extend(reversed(attrs['body']))
                    stack.append(_Context((inner, node.value if kind == 'with' else capability,
                                           unsafe_depth + (kind == 'unsafe'))))
                elif 'body' in attrs:
                    stack.extend(reversed(attrs['body']))
                deferred = inner
            below = operands(node)
            if below or type(below) is not list:
                stack.extend(reversed(below))
        if pending_error is not None:
            raise pending_error
        if check_values:
            _binding_scope(fn, fail)
    if ir.native_providers:
        from crank_lang.semantics.native_callback_effects import verify_native_callback_effects
        try: verify_native_callback_effects(ir)
        except ValueError as error:
            fail(str(error), next(iter(ir.functions.values()), next(iter(ir.native_providers.values()))))
    return ir
