"""Structural invariants for the concrete IR at the emission boundary.

This pass validates representation contracts, not source ownership or lifetime
soundness. Those remain the responsibility of ownership/origins/provenance.
"""
from crank_lang.frontend.c_interop import pointer_converts
from crank_lang.frontend.frontend import ALLOCATOR_FORMS, ENV_POINTER, validate_native_provider_declaration, validate_foreign_declaration, Fault, Ty, TYPES, expression_children, mentions_ref, borrowed_type
from crank_lang.frontend.frontend import (BOOL, VOID, CONSTANT_OPERATORS, LANGUAGE_INTEGERS, TYPE_OPERAND_POSITIONS,
                                          NUMBERS, time_assignment, time_arithmetic)
from crank_lang.semantics.ownership import owns


class IRInvariantError(Fault):
    def __init__(self, message, node):
        self.node = node
        super().__init__('I001', 'Compiler IR invariant: ' + message, node.token)


def _fail(message, node):
    raise IRInvariantError(message, node)


def addressable(node):
    """Synthetic lengths are values; actual fields/elements retain storage."""
    while True:
        kind = node.kind
        if kind == 'name':
            return 'binding' in node.attrs or node.value == 'context'
        if kind == 'deref':
            return node.children[0].attrs.get('resolved', _VOID).name == 'ref'
        if kind == 'member':
            base = node.children[0]
            if node.value == 'len' and base.attrs.get('resolved', _VOID).name in {'array', 'buffer', 'slice', 'str'}:
                return False
            node = base
        elif kind in {'index', 'enum_borrow'}:
            node = node.children[0]
        else:
            return False


def operands(node, parts=None):
    """Reuse the verifier's split when all call arguments are runtime operands."""
    if node.kind == 'call':
        if parts is None:
            return expression_children(node)
        # Match expression_children on the original spelling, even when
        # call_parts has qualified a call through a local function value.
        callee = node.children[0].value
        if callee == 'native_allocator' or callee in TYPE_OPERAND_POSITIONS:
            return expression_children(node)
        children = parts[1]
    else:
        children = node.children
    fields = node.attrs.get('fields')
    return [*children, *fields.values()] if fields else children


# Ty is frozen, so the types every node is compared with are built once.
_VOID = Ty('void')
_USIZE = Ty('usize')
_NATIVE_ALLOCATOR = Ty('NativeAllocator')
_ALLOCATOR = Ty('Allocator')
_INJECTED = frozenset({Ty('Arena'), _NATIVE_ALLOCATOR, _ALLOCATOR, Ty('SystemAllocator')})
_NATIVE_CONSUMERS = frozenset({*ALLOCATOR_FORMS.values(), 'allocator_byte_builder_with_capacity',
                               'allocator_read_stdin', 'allocator_read_file', 'os.args', 'os.env'})
_TYPED_KINDS = frozenset({'literal', 'name', 'member', 'index', 'slice', 'cast', 'binary', 'call', 'array', 'record',
                          'enum_is', 'enum_take', 'enum_borrow'})
# The kinds _value_contract has a rule for; every other kind has none.
_CONTRACT_KINDS = frozenset({'cast', 'literal', 'return', 'bind', 'assign', 'if', 'while', 'record', 'member', 'variant',
                             'array', 'index', 'slice', 'prefix', 'binary'})


class _Context(tuple):
    """(deferred, capability, unsafe_depth) to restore; no IR value has this class."""
    __slots__ = ()


def _binding_scope(fn):
    """Declarations are visible only after initialization and inside their block.

    This replay is independent of the node walk and runs after it, so every
    operand list is known to be well formed. A block is its statement iterator,
    the bindings it introduced and the statement to finish when it ends.
    """
    visible = {p.attrs["binding"] for p in fn.attrs["params"]}
    blocks = [(iter(fn.children), set(), None)]
    pending = []
    while blocks:
        statements, introduced, _ = blocks[-1]
        for statement in statements:
            pending.append(statement)
            while pending:
                node = pending.pop()
                kind, attrs = node.kind, node.attrs
                if kind == "name" or kind == "drop":
                    if node.value != "context" and attrs.get("binding") not in visible:
                        _fail("binding is outside its lexical scope or used before initialization", node)
                below = expression_children(node) if kind == "call" or attrs.get("fields") else node.children
                if below:
                    pending.extend(reversed(below))
            attrs = statement.attrs
            if "body" in attrs or "else" in attrs:
                # The body runs first; the statement finishes after its last block.
                finish = statement
                if "else" in attrs:
                    blocks.append((iter(attrs["else"]), set(), finish))
                    finish = None
                if "body" in attrs:
                    inner = {attrs["binding"]} if statement.kind == "for" else set()
                    visible |= inner
                    blocks.append((iter(attrs["body"]), inner, finish))
                break
            _introduce(statement, introduced, visible)
        else:
            _, introduced, finish = blocks.pop()
            visible -= introduced
            if finish is not None:
                _introduce(finish, blocks[-1][1], visible)


def _introduce(statement, introduced, visible):
    """The bindings a completed statement leaves in its block."""
    if statement.kind == "bind":
        added = (statement.attrs["binding"],)
    elif statement.kind == "destructure":
        added = [binding.attrs["binding"] for binding in statement.attrs["bindings"]]
    else:
        return
    introduced.update(added)
    visible.update(added)


def _operand(node, index):
    children = node.children
    if index >= len(children) or not isinstance(children[index].attrs.get("resolved"), Ty):
        _fail(f"{node.kind} has an untyped or missing operand", node)
    return children[index].attrs["resolved"]


def _exact(node, ty, want):
    if ty != want:
        _fail(f"{node.kind} result has type {ty}, expected {want}", node)


def _expect(node, argument_type, want, got):
    if want is got and type(want) is Ty:
        return
    if not isinstance(want, Ty) or not argument_type(want, got):
        _fail(f"{node.kind} operand has type {got}, expected {want}", node)


def _value_contract(node, result, ir, argument_type):
    """Check concrete data flow, including implicit success and slice conversions."""
    kind, op = node.kind, node.value
    ty = node.attrs.get("resolved")
    children = node.children

    if kind == "cast":
        _exact(node, ty, node.attrs.get("type"))
    elif kind == "literal" and type(op) is bool:
        _exact(node, ty, BOOL)
    elif kind == "return":
        if len(children) > 1:
            _fail("return has multiple values", node)
        _expect(node, argument_type, result, _operand(node, 0) if children else VOID)
    elif kind == "bind":
        _expect(node, argument_type, ty, _operand(node, 0))
    elif kind == "assign":
        left = _operand(node, 0)
        _expect(node, argument_type, time_assignment(op, left) or left, _operand(node, 1))
    elif kind in {"if", "while"}:
        _expect(node, argument_type, BOOL, _operand(node, 0))
    elif kind == "record":
        declaration = ir.records.get(ty.name) or ir.contexts.get(ty.name)
        fields = node.attrs.get("fields", {})
        if declaration is None or fields.keys() != {field.value for field in declaration.children}:
            _fail("record initializer disagrees with its fields", node)
        for field in declaration.children:
            _expect(node, argument_type, field.attrs["type"], fields[field.value].attrs.get("resolved"))
    elif kind == "member":
        base = _operand(node, 0)
        if op == "len" and base.name in {"array", "slice", "buffer", "str"}:
            _exact(node, ty, _USIZE)
        else:
            declaration = ir.records.get(base.name) or ir.contexts.get(base.name)
            field = declaration and next((f for f in declaration.children if f.value == op), None)
            if not field:
                _fail("member has no declared field", node)
            _exact(node, ty, field.attrs["type"])
    elif kind == "variant":
        tag = node.attrs.get("tag")
        enum = ir.records.get(ty.name) if isinstance(ty, Ty) else None
        if not enum or enum.kind != "enum" or type(tag) is not int or not 1 <= tag <= len(enum.children):
            _fail("variant has no declared tag", node)
        payload = enum.children[tag - 1].attrs["type"]
        if len(children) != int(payload != VOID):
            _fail("variant payload arity mismatch", node)
        if children:
            _expect(node, argument_type, payload, _operand(node, 0))
    elif kind == "array":
        if ty.name != "array" or len(children) != ty.size and not (node.attrs.get("filled") and len(children) == 1):
            _fail("array initializer disagrees with its extent", node)
        for index in range(len(children)):
            _expect(node, argument_type, ty.elem, _operand(node, index))
    elif kind in {"index", "slice"}:
        base = _operand(node, 0)
        if base.name not in {"array", "slice", "buffer"} or len(children) != (2 if kind == "index" else 3):
            _fail(f"invalid {kind} operands", node)
        for index in range(1, len(children)):
            if _operand(node, index).name not in LANGUAGE_INTEGERS:
                _fail(f"noninteger {kind} bound", node)
        _exact(node, ty, base.elem if kind == "index" else Ty("slice", base.elem))
    elif kind == "prefix" and op != "mut":
        source = _operand(node, 0)
        if op == "try":
            if source.name != "error":
                _fail("try requires an error union", node)
            _exact(node, ty, source.elem)
        elif op == "ref":
            _exact(node, ty, Ty("ref", source))
        elif op == "!":
            _expect(node, argument_type, BOOL, source)
            _exact(node, ty, BOOL)
        elif op == "move":
            _exact(node, ty, source)
        else:
            if op not in {"-", "~"} or source.name not in (LANGUAGE_INTEGERS if op == "~" else NUMBERS):
                _fail("invalid unary operand", node)
            _exact(node, ty, source)
    elif kind == "binary":
        left, right = _operand(node, 0), _operand(node, 1)
        if op == "catch":
            if left.name != "error":
                _fail("catch requires an error union", node)
            _expect(node, argument_type, left.elem, right)
            _exact(node, ty, left.elem)
        elif op in {"and", "or"}:
            _expect(node, argument_type, BOOL, left)
            _expect(node, argument_type, BOOL, right)
            _exact(node, ty, BOOL)
        elif op in {"==", "!="}:
            storage = {"array", "slice", "buffer"}
            if left.name in storage and right.name in storage:
                _expect(node, argument_type, left.elem, right.elem)
            else:
                _expect(node, argument_type, left, right)
            _exact(node, ty, BOOL)
        elif (timed := time_arithmetic(op, left, right)) is not None:
            _exact(node, ty, timed)
        else:
            _expect(node, argument_type, left, right)
            ordering = op in {"<", "<=", ">", ">="}
            if not ordering and op not in CONSTANT_OPERATORS:
                _fail("unknown binary operator", node)
            integers = op in {"&", "|", "^", "<<", ">>", "%"}
            if left.name not in (LANGUAGE_INTEGERS if integers else NUMBERS):
                _fail("invalid arithmetic operand", node)
            _exact(node, ty, BOOL if ordering else left)


def _contains_native(ty):
    return isinstance(ty, Ty) and (ty.name == 'NativeAllocator' or (ty.elem is not None and _contains_native(ty.elem))
                                   or any(map(_contains_native, ty.args)))


def _same(ty, other):
    """ty == other, where one plain Ty object equals itself without a field comparison."""
    return ty is other and type(ty) is Ty or ty == other


class _State:
    """What one verification has established about the types of its IR.

    A Ty is frozen and the declarations do not change during a verification, so
    each answer is kept by type object. The dictionaries hold the object itself:
    its id cannot be reused while they live, and they end with the verification.
    Methods, unlike closures that call themselves, leave no reference cycle.
    """
    __slots__ = ('ir', 'concrete_types', 'concrete_objects', 'authority', 'owning', 'copied')

    def __init__(self, ir):
        self.ir = ir
        self.concrete_types = set()
        self.concrete_objects = {}
        # Whether any type accepted so far is or holds native authority.
        self.authority = False
        self.owning = {}
        self.copied = {}

    def concrete(self, ty, node):
        # A verified type passed every check below; identity avoids rehashing.
        if type(ty) is Ty:
            if self.concrete_objects.get(id(ty)) is ty:
                return
            if ty in self.concrete_types:
                self.concrete_objects[id(ty)] = ty
                return
        if not isinstance(ty, Ty):
            _fail('missing concrete runtime type', node)
        # Compiler-generated dispatch holds the receiver in the first
        # environment word. Its typed result may return a loan of that receiver.
        dispatch_ref = (ty.name == 'fn' and ty.size is None and ty.args
                        and ty.args[0] == Ty(ENV_POINTER) and borrowed_type(ty.elem)
                        and not any(mentions_ref(arg) for arg in ty.args))
        if mentions_ref(ty) and not dispatch_ref:
            target = ty.elem if ty.name == 'ref' else ty.elem.elem if borrowed_type(ty) else None
            if target is None or mentions_ref(target) or target.name in {'slice', 'error'}:
                _fail('nested or stored borrowed-result type', node)
        if ty.name == 'fn' and ty.size is None:
            for part in (ty.elem, *ty.args):
                self.concrete(part, node)
            self.accept(ty)
            return
        if ty.name in ('Ptr', 'MutPtr', 'NullablePtr', 'NullableMutPtr', 'CFn') and ty.args:
            # A raw or C function pointer is one machine word at the C boundary.
            self.accept(ty)
            return
        if ty.args or ty.name == 'Type':
            _fail('unlowered compile-time type ' + str(ty), node)
        if ty.name in {'array', 'slice', 'buffer', 'error', 'ref'}:
            self.concrete(ty.elem, node)
            if ty.name == 'array' and (type(ty.size) is not int or ty.size < 0):
                _fail('nonconcrete array length', node)
        elif ty.name not in TYPES and ty.name not in self.ir.records and ty.name not in self.ir.contexts:
            _fail('unknown concrete type ' + str(ty), node)
        self.accept(ty)

    def accept(self, ty):
        self.concrete_types.add(ty)
        self.concrete_objects[id(ty)] = ty
        if not self.authority:
            try:
                self.authority = _contains_native(ty)
            except TypeError:
                self.authority = True  # Malformed parts: every later question asks the type itself.

    def native(self, ty):
        """Whether a type is or holds the native allocator authority."""
        if not self.authority and self.concrete_objects.get(id(ty)) is ty:
            return False
        return _contains_native(ty)

    def owns(self, ty):
        if self.owning.get(id(ty)) is ty:
            return True
        if self.copied.get(id(ty)) is ty:
            return False
        result = owns(ty, self.ir.records)
        if ty.elem is not None or ty.name in self.ir.records:
            (self.owning if result else self.copied)[id(ty)] = ty
        return result

    def readonly_owner_projection(self, node):
        while True:
            kind = node.kind
            if kind == 'index':
                source = node.children[0].attrs.get('resolved')
                if source is not None and source.name == 'slice' and self.owns(source.elem):
                    return True
            elif kind not in {'member', 'deref', 'enum_borrow'}:
                return False
            node = node.children[0]

    def declare(self, node, ty, declared):
        identity = node.attrs.get('binding')
        if identity not in self.ir.binding_info:
            _fail('declaration has no binding metadata', node)
        info = self.ir.binding_info[identity]
        if info['name'] != node.value or not _same(info['type'], ty) or identity in declared:
            _fail('declaration disagrees with binding metadata', node)
        if type(ty) is not Ty or self.concrete_objects.get(id(ty)) is not ty:
            self.concrete(ty, node)
        declared.add(identity)

    def declarations(self, fn, declared, borrowed):
        """Check the signature, then every declaration in source order."""
        self.concrete(fn.attrs.get('return'), fn)
        for p in fn.attrs['params']:
            attrs = p.attrs
            mutable, readonly = attrs.get('mutable'), attrs.get('readonly')
            if attrs.get('comptime'):
                _fail('compile-time parameter survived lowering', p)
            if mutable and attrs['type'].name == 'slice' and self.owns(attrs['type'].elem): _fail('mutable view of owning elements', p)
            if mutable and borrowed_type(attrs['type']): _fail('mutable borrowed descriptor', p)
            if mutable and readonly:
                _fail('parameter has conflicting borrow modes', p)
            self.declare(p, attrs.get('type'), declared)
            if mutable or readonly:
                borrowed.add(attrs['binding'])
        blocks = [iter(fn.children)]
        while blocks:
            for node in blocks[-1]:
                kind, attrs = node.kind, node.attrs
                if kind == 'bind':
                    ty = attrs['resolved']
                    if attrs.get('mutable') and borrowed_type(ty): _fail('mutable borrowed descriptor', node)
                    self.declare(node, ty, declared)
                    if attrs.get('borrow_alias'): borrowed.add(attrs['binding'])
                elif kind == 'destructure':
                    for binding in attrs['bindings']: self.declare(binding, binding.attrs.get('resolved'), declared)
                elif kind == 'for':
                    source = node.children[0].attrs['resolved']
                    if source.name == 'slice' and attrs.get('mutable') and self.owns(source.elem): _fail('mutable iteration over owning slice', node)
                    self.declare(node, source.elem, declared)
                    if attrs.get('borrow_alias') or attrs.get('mutable'):
                        borrowed.add(attrs['binding'])
                if 'body' in attrs or 'else' in attrs:
                    # The body, then the else, then what follows this statement.
                    if 'else' in attrs: blocks.append(iter(attrs['else']))
                    if 'body' in attrs: blocks.append(iter(attrs['body']))
                    break
            else:
                blocks.pop()

    def native_binding(self, node, native_constructors):
        """A binding whose type is an allocator or holds native authority."""
        ty = node.attrs.get('resolved')
        if ty == _ALLOCATOR:
            init = node.children[0]
            if node.attrs.get('borrow_alias') or init.kind != 'call' or init.children[0].value != 'allocator_of':
                _fail('a local allocator has no owner', node)
        if self.native(ty):
            init = node.children[0]
            valid = (ty == _NATIVE_ALLOCATOR and node.attrs.get('mutable') and not node.attrs.get('borrow_alias')
                     and init.kind == 'prefix' and init.value == 'try' and init.children[0].kind == 'call'
                     and init.children[0].children[0].value == 'native_allocator')
            if not valid: _fail('native authority must be directly constructed into a mutable local', node)
            native_constructors.add(id(init.children[0]))

    def native_operand(self, name, index, arg, deferred, native_arguments):
        """A mutable operand of the native allocator type."""
        if deferred: _fail('deferred native authority', arg)
        target = self.ir.functions.get(name)
        valid = index == 0 and name in _NATIVE_CONSUMERS
        if target and index < len(target.attrs['params']):
            param = target.attrs['params'][index]
            valid = param.attrs.get('mutable') and param.attrs['type'] in (_NATIVE_ALLOCATOR, _ALLOCATOR)
        if not valid or arg.children[0].kind != 'name': _fail('invalid native authority operand', arg)
        native_arguments.add(id(arg.children[0]))

    def call(self, node, parts, unsafe_depth, native_constructors):
        """Check a resolved call against the signature it names."""
        ir = self.ir
        name, args = parts
        target = ir.functions.get(name) or ir.foreign_functions.get(name)
        if name == 'native_allocator':
            if not unsafe_depth or id(node) not in native_constructors:
                _fail('native constructor requires lexical unsafe and immediate try binding', node)
            if len(args) != 1 or args[0].kind != 'name' or args[0].value not in ir.native_providers:
                _fail('native constructor has no declared descriptor', node)
            result = node.attrs['resolved']
            if (node.attrs.get('native_provider_symbol') != ir.native_providers[args[0].value].attrs['c_symbol']
                    or result.name != 'error' or result.elem != _NATIVE_ALLOCATOR):
                _fail('native constructor descriptor or result mismatch', node)
        if name in ir.foreign_functions:
            if not unsafe_depth: _fail('foreign call outside lexical unsafe scope', node)
            if node.attrs.get('resolved') != target.attrs['return']:
                _fail('foreign call result type mismatch', node)
            actuals = [a.children[0] if a.kind == 'prefix' and a.value == 'mut' else a
                       for a in args]
            for actual, parameter in zip(actuals, target.attrs['params']):
                got, want = actual.attrs.get('resolved'), parameter.attrs['type']
                byte_storage = (got is not None and got.name in {'array', 'buffer', 'slice'}
                                and got.elem == want.elem)
                if got != want and not (want.name == 'slice' and byte_storage) and not pointer_converts(want, got):
                    _fail('foreign call operand type mismatch', actual)
        if target:
            params = target.attrs['params']
            if len(args) != len(params): _fail('resolved call arity mismatch', node)
            for index, (arg, p) in enumerate(zip(args, params)):
                mut = arg.kind == 'prefix' and arg.value == 'mut'
                if mut != bool(p.attrs.get('mutable')):
                    _fail('resolved call mutable operand mismatch', arg)
                readonly = p.attrs.get('readonly')
                actual = arg.children[0] if mut else arg
                place = addressable(actual) if mut else None
                # A c.mut_slice_from view is a descriptor of C memory, not guest storage.
                if mut and not place and not actual.attrs.get('raw_mutable') and not (actual.kind == 'slice' and p.attrs['type'].name == 'slice' and addressable(actual.children[0])):
                    _fail('mutable operand has no addressable storage', arg)
                want = p.attrs['type']
                if readonly:
                    owning = self.owns(want)
                    if place is None:
                        place = addressable(actual)
                    if owning and not place:
                        _fail('owning readonly operand has no addressable storage', arg)
                if (mut or place) and want.name != 'slice':
                    got = actual.attrs.get('resolved')
                    if not _same(want, got):
                        injection = node.attrs.get('allocator_injections', {}).get(index)
                        if not (mut and want == _ALLOCATOR and got in _INJECTED and injection == got):
                            _fail('borrowed operand storage type disagrees with parameter', arg)

    def function(self, fn, check_values, argument_type):
        ir = self.ir
        native_arguments, native_constructors = set(), set()
        if self.native(fn.attrs.get('return')): _fail('returned native authority', fn)
        for param in fn.attrs['params']:
            if self.native(param.attrs['type']) and (param.attrs['type'] != _NATIVE_ALLOCATOR or not param.attrs.get('mutable')):
                _fail('native authority requires a direct mutable parameter', param)
        declared, borrowed = set(), set()
        # Native-authority failures precede every other failure of this function,
        # so the remaining checks run first with their first failure deferred.
        # One preorder walk then performs native and node checks together. Its
        # lexical context lives in three locals; a _Context entry restores them
        # where a defer, with or unsafe statement changed them, so the stack
        # holds bare nodes and no tuple is built per node.
        try:
            self.declarations(fn, declared, borrowed)
        except Exception as error:
            pending_error = error
        else:
            pending_error = None
        visiting = pending_error is None
        concrete_objects = self.concrete_objects
        binding_info, call_parts, children_of = ir.binding_info, ir.call_parts, operands
        deferred, capability, unsafe_depth = False, fn.attrs.get('using'), 0
        stack = list(reversed(fn.children))
        while stack:
            node = stack.pop()
            if node.__class__ is _Context:
                deferred, capability, unsafe_depth = node
                continue
            kind = node.kind
            parts = None
            if kind == 'call':
                parts = call_parts(node)
                for index, arg in enumerate(parts[1]):
                    if arg.kind == 'prefix' and arg.value == 'mut' and arg.children[0].attrs.get('resolved') == _NATIVE_ALLOCATOR:
                        self.native_operand(parts[0], index, arg, deferred, native_arguments)
            attrs = node.attrs
            if kind == 'bind':
                ty = attrs.get('resolved')
                if self.authority or ty.__class__ is not Ty or concrete_objects.get(id(ty)) is not ty or ty.name == 'Allocator':
                    self.native_binding(node, native_constructors)
            if visiting:
                try:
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
                            _fail('native authority escaped a direct mutable argument', node)
                    elif kind == 'assign':
                        if self.readonly_owner_projection(node.children[0]):
                            _fail('write through an owning-element view', node)
                    elif kind == 'prefix':
                        if node.value == 'mut' and self.readonly_owner_projection(node.children[0]):
                            _fail('mutable borrow through an owning-element view', node)
                    if 'resolved' in attrs:
                        ty = attrs['resolved']
                        # concrete() returns at once for a type object it already passed.
                        if type(ty) is not Ty or concrete_objects.get(id(ty)) is not ty:
                            self.concrete(ty, node)
                    elif kind in _TYPED_KINDS:
                        _fail('value has no resolved type', node)
                    if check_values and kind in _CONTRACT_KINDS:
                        _value_contract(node, fn.attrs['return'], ir, argument_type)
                    if kind in {'name', 'drop'}:
                        identity = attrs.get('binding')
                        if kind == 'name' and node.value == 'context':
                            if (capability is None or capability not in ir.contexts or identity is not None
                                    or attrs.get('resolved') != Ty(capability)):
                                _fail('implicit context disagrees with active capability storage', node)
                        else:
                            if identity not in declared:
                                _fail('reference has no declaration in this function', node)
                            info = binding_info[identity]
                            ty = attrs.get('type') if kind == 'drop' else attrs.get('resolved')
                            known = info['type']
                            # One plain Ty object equals itself; any other pair is compared in full.
                            if info['name'] != node.value or (known is not ty or type(ty) is not Ty) and known != ty:
                                _fail('reference disagrees with binding metadata', node)
                            if kind == 'drop' and (identity in borrowed or not self.owns(ty)):
                                _fail('cleanup targets borrowed or nonowning storage', node)
                    elif kind == 'index':
                        if 'proof' in attrs:
                            # An unchecked index names its proof; slab-brand is the only one
                            # carried in IR (range and fixed-array proofs stay in the backend).
                            base, index = node.children
                            source = base.attrs.get('resolved')
                            if (attrs['proof'] != 'slab-brand' or source is None or source.name != 'buffer' or source.size != 'slab'
                                    or index.kind != 'cast' or not index.attrs.get('id_index')
                                    or index.children[0].attrs.get('resolved') != Ty('u32', source.elem, 'id')):
                                _fail('unchecked index without a recognised proof', node)
                    elif kind == 'deref':
                        source = node.children[0].attrs.get('resolved')
                        if source is None or source.name != 'ref' or source.elem != attrs.get('resolved') or not attrs.get('borrowed_projection'):
                            _fail('invalid borrowed-result dereference', node)
                    elif parts is not None:
                        self.call(node, parts, unsafe_depth, native_constructors)
                except Exception as error:
                    pending_error, visiting = error, False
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
            below = children_of(node, parts)
            if type(below) is list:
                if below:
                    if len(below) == 1:
                        stack.append(below[0])
                    elif len(below) == 2:
                        stack.append(below[1])
                        stack.append(below[0])
                    else:
                        stack.extend(reversed(below))
            else:
                stack.extend(reversed(below))
        if pending_error is not None:
            raise pending_error
        if check_values:
            _binding_scope(fn)


def verify_ir(ir):
    from crank_lang.ir.pass_verify import _argument_type, enabled
    check_values = enabled()
    state = _State(ir)
    for record in ir.records.values():
        for field in record.children:
            ty = field.attrs.get("type")
            if mentions_ref(ty):
                from crank_lang.frontend.frontend import dyn_loan_result
                owner = ir.records.get(record.value.removesuffix("$table"))
                if not (owner and owner.attrs.get("dyn_methods") and record.value.startswith(("dyn$", "mutdyn$"))
                        and field.value.startswith("code") and ty.name == "fn" and ty.size is None
                        and ty.args[:1] == (Ty(ENV_POINTER),) and dyn_loan_result(ty.elem)):
                    # A reference field of an ordinary record (docs/reference/stored-views.md).
                    if not (ty.name == "ref" and record.kind == "type" and not mentions_ref(ty.elem)): _fail('stored borrowed-result field', field)
            state.concrete(field.attrs.get('type'), field)

    foreign_symbols = {}
    c_records = {name: record for name, record in ir.records.items() if getattr(record, "attrs", {}).get("c_layout")}
    for name, fn in ir.foreign_functions.items():
        try:
            validate_foreign_declaration(fn, c_records)
        except Fault:
            _fail('invalid foreign declaration', fn)
        if name != fn.value or (name in ir.functions and not fn.attrs.get('callback')):
            _fail('foreign identity collides with guest function', fn)
        signature = (tuple((p.attrs['type'], bool(p.attrs.get('mutable')),
                            bool(p.attrs.get('readonly')))
                           for p in fn.attrs['params']), fn.attrs['return'])
        symbol = fn.attrs['c_symbol']
        if symbol in foreign_symbols and foreign_symbols[symbol] != signature:
            _fail('conflicting foreign symbol signatures', fn)
        foreign_symbols[symbol] = signature
    for name, provider in ir.native_providers.items():
        validate_native_provider_declaration(provider)
        if name != provider.value or name in ir.functions or name in ir.foreign_functions:
            _fail('native provider identity collision', provider)
        symbol = provider.attrs['c_symbol']
        if symbol in foreign_symbols: _fail('provider symbol collides with foreign function', provider)
    for record in ir.records.values():
        for field in record.children:
            if state.native(field.attrs['type']): _fail('stored native authority', field)
    for fn in ir.functions.values():
        state.function(fn, check_values, _argument_type)
    if ir.native_providers:
        from crank_lang.semantics.native_callback_effects import verify_native_callback_effects
        try: verify_native_callback_effects(ir)
        except ValueError as error:
            _fail(str(error), next(iter(ir.functions.values()), next(iter(ir.native_providers.values()))))
    return ir
