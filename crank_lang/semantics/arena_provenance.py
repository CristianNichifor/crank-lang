"""Typed owner provenance, checked transfer effects, and Arena cleanup proofs.

Owning leaves distinguish a Buffer slab's domain from the domains of its
contained elements. Formal input atoms are substituted at concrete call sites;
only actual arena dependencies become lifetime edges in binding metadata.
"""
from collections import defaultdict, deque
from dataclasses import dataclass, field
from crank_lang.frontend.builtin_registry import having
from crank_lang.frontend.frontend import ALLOCATOR_FORMS, TYPE_OPERAND_POSITIONS, borrowed_type, ENV_POINTER, Fault, Ty, VOID, expression_children, ARENA_INTRINSICS, BUFFER_MUTATION_INTRINSICS, BYTE_BUILDER_MUTATION_INTRINSICS
from crank_lang.integer_types import INTEGER_RANGES
from crank_lang.semantics.liveness import effective_live
from crank_lang.semantics.ownership import owns, owner_predicate

SLAB = ('slab',)
ELEMENT = ('element',)
SUCCESS = ('success',)
ARENA = ('arena',)
# These comparisons recur for every binding and projection on every pass.
# Ty is immutable. Keep structural equality, including size and type arguments.
_ARENA_TYPE = Ty('Arena')
_ALLOCATOR_TYPE = Ty('Allocator')
_SYSTEM_TYPE = Ty('SystemAllocator')
PLAIN_TYPES = frozenset(INTEGER_RANGES) | {'bool', 'f32', 'f64', 'void'}
AUTHORITY_TYPES = {'Arena', 'NativeAllocator', 'Allocator', 'SystemAllocator'}
_STORAGE_OPERATIONS = frozenset(ALLOCATOR_FORMS.values())
ALLOCATOR_INTRINSICS = {'system_allocator', 'allocator_of', 'allocator_byte_builder_with_capacity',
                        'allocator_read_stdin', 'allocator_read_file', 'os.args', 'os.env'} | _STORAGE_OPERATIONS
# Builtins that allocate from the authority named first.
_SOURCED_INTRINSICS = _STORAGE_OPERATIONS | {'allocator_byte_builder_with_capacity', 'allocator_read_stdin', 'allocator_read_file', 'os.args', 'os.env'}
_CHANGING_INTRINSICS = (BUFFER_MUTATION_INTRINSICS | BYTE_BUILDER_MUTATION_INTRINSICS | ARENA_INTRINSICS | ALLOCATOR_INTRINSICS
                        | {'byte_builder.with_capacity_in', 'slab_push', 'slab_reserve', 'slab_clear'})
_DEFAULT_CONSTRUCTORS = frozenset({'buffer', 'buffer.reserve', 'slab_reserve', 'buffer.fill', 'clone', 'read_stdin', 'byte_builder.with_capacity'})
_BUFFER_GROWTH = frozenset({'buffer.grow', 'buffer.push', 'buffer.append', 'buffer.extend'})
_BUILDER_GROWTH = frozenset({'byte_builder.reserve', 'byte_builder.append_slice'})
_DEFAULT_ALLOCATION_CALLS = _DEFAULT_CONSTRUCTORS | _BUFFER_GROWTH | _BUILDER_GROWTH
# A read of a place holds no value of its own for cleanup to register.
_PLACE_KINDS = frozenset({'name', 'member', 'index', 'enum_borrow'})
_UNSET = object()
MAX_PATHS = 8192
MAX_UPDATES = 100000


# Builtins whose result holds no owner and no arena: they need no summary of their own.
_NO_OWNER_EFFECT_INTRINSICS = having("no_owner_effect")


def fail(node, message, code='E172', hint=''):
    raise Fault(code, message, node.token, hint)


def loop_target(loops, jump, outside):
    """What `loops` records for the loop a break or continue leaves; `outside` when none encloses it."""
    for label, value in reversed(loops):
        if jump.value in {None, label}: return value
    return outside


def walk(node):
    """Every node below and including this one: a node, its else, its body, then its operands, each in source order."""
    pending = [node]
    pop, extend = pending.pop, pending.extend
    while pending:
        item = pop()
        yield item
        attrs = item.attrs
        # Read after the yield, as the consumer may have changed the node. Only a call leaves operands out.
        children = expression_children(item) if item.kind == 'call' or attrs.get('fields') else item.children
        if children: extend(reversed(children))
        if 'body' in attrs: extend(reversed(attrs['body']))
        if 'else' in attrs: extend(reversed(attrs['else']))


def contains_arena(ty, records, *, known=None):
    """Share completed answers within one immutable set of declarations."""
    if ty.elem is None and not ty.args and ty.name not in records: return ty.name in AUTHORITY_TYPES
    seen, pending = set(), [ty]
    while pending:
        item = pending.pop()
        answer = known.get(item) if known is not None else None
        if answer is False: continue
        if answer or item.name in AUTHORITY_TYPES:
            # Siblings visited before this path need not hold an arena.
            if known is not None: known[ty] = True
            return True
        if item in seen: continue
        seen.add(item)
        if item.elem is not None: pending.append(item.elem)
        pending.extend(item.args)
        declaration = records.get(item.name)
        if declaration: pending.extend(f.attrs['type'] for f in declaration.children)
    # Only an exhausted search proves absence for every visited type,
    # including a cycle of declarations.
    if known is not None: known.update(dict.fromkeys(seen, False))
    return False


class ClosureTypes:
    """Which types hold an own fn value, and which hold its environment pointer.

    A lowered own fn is an enum of environment buffers or a record with an EnvPtr
    (closures_escaping.py). The pointer owns nothing, so the owner rules pass it
    by; it depends on its arena all the same."""
    def __init__(self, records):
        self.records, self.known = records, {}
        # Without one no type can hold a closure, and every answer is no.
        self.any = any(r.attrs.get('closure_value') for r in records.values())

    def holds(self, ty):
        """(a closure, an environment pointer) anywhere inside a value of this type."""
        if not self.any: return False, False
        if ty not in self.known:
            closure = pointer = False
            seen, pending = {ty}, [ty]
            while pending:
                item = pending.pop()
                declaration = self.records.get(item.name)
                pointer |= item.name == ENV_POINTER
                closure |= declaration is not None and bool(declaration.attrs.get('closure_value'))
                if item.name == 'fn': continue  # names the types it passes, holds none
                fields = () if declaration is None else (f.attrs.get('type') for f in declaration.children)
                parts = {part for part in (item.elem, *item.args, *fields) if isinstance(part, Ty)}
                pending.extend(parts - seen); seen |= parts
            self.known[ty] = closure, pointer
        return self.known[ty]

    def closure(self, ty): return self.holds(ty)[0]

    def pointer(self, ty): return self.holds(ty)[1]

    def fail(self, node, ty, message, closure, hint=''):
        """E230 with the closure's message when the value of type ty holds one, else E172."""
        if ty is not None and self.closure(ty): raise Fault('E230', closure, node.token, hint)
        fail(node, message)


def made_at(info):
    return f"{info['name']} is made on line {info['token'].line} and ends with its block."


@dataclass(frozen=True)
class Atom:
    kind: str  # input owner leaf, arena parameter, borrowed backing, local arena
    index: int
    path: tuple = ()


_SYSTEM_ALLOCATION = frozenset({Atom('system', 0)})


def joined(*pvs):
    result = {}
    for pv in pvs:
        for path, atoms in pv.items():
            if atoms: result[path] = result.get(path, frozenset()) | frozenset(atoms)
    return result


def prefix(pv, path):
    return {path + key: atoms for key, atoms in pv.items()}


def project(pv, path):
    return {key[len(path):]: atoms for key, atoms in pv.items() if key[:len(path)] == path}


def at(pv, path):
    """project() for the path of a Place, which may go through one of several variants (Place.path)."""
    for index, part in enumerate(path):
        if type(part) is tuple: return joined(*(at(pv, path[:index] + choice + path[index + 1:]) for choice in part))
    return project(pv, path)


def slab_at(pv, path):
    """Only the slab of this place, without collecting every nested owner.

    An enum borrow may select more than one variant. Keep the full
    projection for those paths so overlapping alternatives still join.
    """
    for part in path:
        if type(part) is tuple: return frozenset(at(pv, path).get(SLAB, ()))
    return frozenset(pv.get(path + SLAB, ()))


def payload_path(node):
    """The path from an enum to what enum_take or enum_borrow reads of it: a choice for an arm of several variants."""
    if 'layouts' in node.attrs and node.kind == 'enum_borrow':
        return (tuple(('variant', tag) + (() if held is None else ('field', held)) for tag, held in node.attrs['layouts']),)
    if 'tags' in node.attrs: return (tuple(('variant', tag) for tag in node.attrs['tags']),)
    return ('variant', node.attrs['tag'])


def all_atoms(pv):
    result = set()
    for atoms in pv.values(): result.update(atoms)
    return result


def describe(pv):
    return [{'path': list(path), 'roots': [{'kind': a.kind, 'index': a.index, 'path': list(a.path)}
             for a in sorted(atoms, key=lambda a: (a.kind, a.index, a.path))]}
            for path, atoms in sorted(pv.items())]


@dataclass
class Value:
    pv: dict = field(default_factory=dict)
    backing: frozenset = frozenset()

    def atoms(self): return all_atoms(self.pv) | set(self.backing)


@dataclass(frozen=True)
class Place:
    binding: int
    path: tuple = ()  # a tuple in it is a choice of paths: one of them, by the variant that is there
    backing: frozenset = frozenset()


@dataclass
class Summary:
    returned: dict = field(default_factory=dict)
    return_backing: frozenset = frozenset()
    stores: dict = field(default_factory=dict)  # (parameter index, target path) -> leaf PV
    borrow_stores: dict = field(default_factory=dict)
    deferred: frozenset = frozenset()
    releases: frozenset = frozenset()  # atoms of owners destroyed by field replacement through mut parameters
    restricted: frozenset = frozenset()
    allocates_from: frozenset = frozenset()
    constructs: frozenset = frozenset()
    checked: bool = False
    unknown_foreign: bool = False

    def grow(self, other):
        before = (self.returned, self.return_backing, self.stores, self.borrow_stores, self.deferred, self.releases, self.restricted, self.allocates_from, self.constructs, self.unknown_foreign)
        self.returned = joined(self.returned, other.returned)
        self.return_backing |= other.return_backing
        self.stores = {key: joined(self.stores.get(key, {}), other.stores.get(key, {}))
                       for key in self.stores.keys() | other.stores.keys()}
        self.borrow_stores = {key: self.borrow_stores.get(key, frozenset()) | other.borrow_stores.get(key, frozenset())
                              for key in self.borrow_stores.keys() | other.borrow_stores.keys()}
        self.deferred |= other.deferred
        self.releases |= other.releases
        self.restricted |= other.restricted
        self.allocates_from |= other.allocates_from
        self.constructs |= other.constructs
        self.unknown_foreign |= other.unknown_foreign
        return before != (self.returned, self.return_backing, self.stores, self.borrow_stores, self.deferred, self.releases, self.restricted, self.allocates_from, self.constructs, self.unknown_foreign)


def scc_order(functions, graph):
    """Strongly connected components of functions, callees first, also within one as far as its cycles allow.

    Roots and edges follow function definition order, so the schedule never
    depends on string hashing (PYTHONHASHSEED).
    """
    order = {name: index for index, name in enumerate(functions)}
    edges = {name: sorted(graph[name], key=order.__getitem__) for name in functions}
    index, low, stack, on_stack, components, left = {}, {}, [], set(), [], {}
    for root in functions:
        if root in index: continue
        work = [(root, iter(edges[root]))]
        index[root] = low[root] = len(index); stack.append(root); on_stack.add(root)
        while work:
            name, successors = work[-1]
            for callee in successors:
                if callee not in index:
                    index[callee] = low[callee] = len(index); stack.append(callee); on_stack.add(callee)
                    work.append((callee, iter(edges[callee])))
                    break
                if callee in on_stack: low[name] = min(low[name], index[callee])
            else:
                work.pop()
                left[name] = len(left)
                if work: low[work[-1][0]] = min(low[work[-1][0]], low[name])
                if low[name] == index[name]:
                    component = []
                    while True:
                        member = stack.pop(); on_stack.discard(member); component.append(member)
                        if member == name: break
                    components.append(sorted(component, key=left.__getitem__))
    return components


class ArenaProvenance:
    skip_settled_passes = True
    fold_enforcement = True
    reuse_operands = True
    skip_unused_places = True
    export_effects = True

    def __init__(self, ir, *, defer_index=False):
        self.passes = self.replays = self.function_runs = 0
        # The editor discards this IR immediately after checking. Record
        # functions with cleanup obligations as we write their annotations.
        self.cleanup_functions, self.region_functions = set(), set()
        self.ir, self.info = ir, ir.binding_info
        self.owns = owner_predicate(ir.records)
        self.summaries = {name: ir.imported[name].memory if name in ir.imported else Summary() for name in ir.functions}
        self.shapes = {}
        self.field_types = {}
        # Expressions only read their operands' values. Binding updates
        # replace values, so empty results can share one per analysis.
        self.empty = Value()
        self.parameter_values = {}
        self.types = ClosureTypes(ir.records)
        self.enforce = False
        self.operands, self.epoch = {}, 0
        self.scope_of = {}
        self.nodes = {}
        # For the batches of pooled spawns: the allocators a call may use or release into, by the
        # node of the call or of the authority named, and every atom a parameter receives, by (function, index); both name (function, atom).
        self.call_allocators = defaultdict(set)
        self.call_reads = defaultdict(set)  # of a spawned call: the arenas behind its views and refs
        self.received = defaultdict(set)
        self.sources = {}  # binding -> the (function, atom) pairs its value may come from
        self.passed_at = {}  # caller -> {(function, index, atom): the first call that passes it}, for a message
        if not defer_index: self.index_functions(ir.functions.values())

    def require_index(self, identity):
        # A store needs its destination node and may compare its scope to
        # a local arena. A fixed region needs the backing declaration too.
        # All are bindings in this same function, even on a loop replay.
        if identity not in self.nodes:
            self.index_functions((self.function_node,))

    def index_functions(self, functions):
        for function in functions:
            for param in function.attrs['params']:
                self.scope_of[param.attrs['binding']] = (function.value,)
                self.nodes[param.attrs['binding']] = param
            self.index_scope(function.children, (function.value,))

    def summary_callees(self, name):
        captured = getattr(self.ir, '_summary_callees', None)
        if captured is not None and name in captured: return captured[name]
        return self.callees(self.ir.functions[name])

    def callees(self, function):
        """Summarized functions called from the nodes walk() reaches."""
        found, summaries, pending = set(), self.summaries, [function]
        pop, extend = pending.pop, pending.extend
        while pending:
            node = pop()
            attrs = node.attrs
            if node.kind == 'call':
                if 'indirect' not in attrs and node.children[0].value in summaries: found.add(node.children[0].value)
                extend(expression_children(node))
            else:
                if node.children: extend(node.children)
                if 'fields' in attrs: extend(attrs['fields'].values())
            if 'body' in attrs: extend(attrs['body'])
            if 'else' in attrs: extend(attrs['else'])
        return found

    def index_scope(self, body, scope):
        for index, node in enumerate(body):
            if node.kind == 'bind':
                identity = node.attrs['binding']
                self.scope_of[identity] = scope
                self.nodes[identity] = node
            elif node.kind == 'destructure':
                for binding in node.attrs['bindings']:
                    identity = binding.attrs['binding']
                    self.scope_of[identity] = scope
                    self.nodes[identity] = binding
            elif node.kind == 'for':
                identity = node.attrs['binding']
                self.scope_of[identity] = scope + (index, 'body')
                self.nodes[identity] = node
            attrs = node.attrs
            if 'body' in attrs: self.index_scope(attrs['body'], scope + (index, 'body'))
            if 'else' in attrs: self.index_scope(attrs['else'], scope + (index, 'else'))

    def shape(self, ty, node):
        cached = self.shapes.get(ty)
        if cached is not None: return cached
        pending, visits = [(ty, None)], 0
        while pending:
            current, children = pending.pop()
            if current in self.shapes: continue
            visits += 1
            if visits > MAX_PATHS * 4:
                fail(node, 'Owner shape analysis exceeds the bounded work budget', 'E183')
            if children is None:
                # Resume with the same edges after the child shapes are ready.
                children = []
                if current.name == 'buffer': children = [(ELEMENT, current.elem)]
                elif current.name == 'error': children = [(SUCCESS, current.elem)]
                elif current.name == 'ref': children = [((), current.elem)]
                elif current.name in {'array', 'slice'}: children = [(ELEMENT, current.elem)]
                elif current.name in self.ir.records:
                    record = self.ir.records[current.name]
                    children = [(('variant', i) if record.kind == 'enum' else ('field', f.value), f.attrs['type'])
                                for i, f in enumerate(record.children, 1)]
                pending.append((current, children))
                pending.extend((child, None) for _, child in children if child not in self.shapes)
                continue
            result = [ARENA] if current.name in {'Arena', 'NativeAllocator'} else [SLAB] if current.name in {'buffer', 'ByteBuilder', ENV_POINTER} else []
            for part, child in children:
                result.extend(part + path for path in self.shapes[child])
                if len(result) > MAX_PATHS:
                    fail(node, 'Owner provenance exceeds the bounded shape budget', 'E183')
            self.shapes[current] = tuple(result)
        return self.shapes[ty]

    def observe(self, value):
        if self.defer_mode: self.found.deferred |= frozenset(value.atoms())
        return value

    def concrete_roots(self, atoms):
        result = set()
        for atom in atoms:
            if atom.kind == 'local': result.add(atom.index)
            elif atom.kind in {'arena', 'allocator'}: result.add(self.params[atom.index].attrs['binding'])
        return result

    def annotate(self, identity, node):
        if not self.enforce: return
        value = self.values.get(identity)
        if value is None or not (value.pv or value.backing):
            if self.ir.task_functions: self.sources[identity] = set()
            return
        atoms = value.atoms()
        if self.ir.task_functions: self.sources[identity] = {(self.function_node.value, atom) for atom in atoms}
        roots = self.concrete_roots(atoms)
        if roots:
            previous = set(self.info[identity].get('arena_roots', ()))
            ordered = sorted(previous | roots)
            if not self.export_effects: self.cleanup_functions.add(self.function_node.value)
            self.info[identity]['arena_roots'] = ordered
            node.attrs['arena_roots'] = ordered.copy()
        if value.pv and self.export_effects:
            self.info[identity]['owner_provenance'] = describe(value.pv)
            node.attrs['owner_provenance'] = describe(value.pv)

    def invalidate(self):
        """Forget every operand value: binding state, the open pass or the reading mode may differ now."""
        self.epoch += 1
        if self.operands: self.operands = {}

    def operand(self, node):
        """The value of a projection's base, evaluated once while nothing it reads can change.

        address() derives the storage of an unplaced projection from its base
        again, after expr() has evaluated that base. A repeated evaluation
        joins the same roots into the same state and reaches the same checks,
        so its value is kept until the first bind, store, alias, statement,
        pass or change of defer mode. An evaluation that changed state itself
        is not kept: its repeat may read more than it did.
        """
        if not self.reuse_operands: return self.expr(node)
        known = self.operands.get(id(node))
        if known is not None: return known
        epoch = self.epoch
        value = self.expr(node)
        if epoch == self.epoch: self.operands[id(node)] = value
        return value

    def changed(self, identity):
        """Record that a binding's state changed after a read in an open pass."""
        seen = self.read.get(identity, 0)
        if seen > self.stale: self.stale = seen

    def alias(self, identity, location):
        if self.aliases.get(identity) != location: self.changed(identity)
        self.invalidate()
        self.aliases[identity] = location

    def bind(self, identity, value, node):
        previous = self.values.get(identity, self.empty)
        merged = previous
        if value.pv or value.backing:
            merged = Value(joined(previous.pv, value.pv), previous.backing | value.backing)
            if merged != previous:
                self.value_growth += 1
                self.changed(identity)
        self.invalidate()
        self.values[identity] = merged
        self.annotate(identity, node)

    @staticmethod
    def slice_value(value, backing=frozenset()):
        """A slice keeps the element paths as-is, plus the storage it borrows."""
        if not value.pv and not backing: return value
        # Removing the element prefix then immediately restoring it used
        # two dictionaries and rebuilt each key. Keep matching keys once.
        elements = {path: roots for path, roots in value.pv.items() if path and path[0] == ELEMENT[0]}
        return Value(elements, value.backing | backing)

    def adapt(self, value, source, target):
        # Adapting a path never creates roots or changes backing storage.
        if not value.pv or source == target: return value
        if target.name == 'error':
            payload = self.adapt(value, source, target.elem)
            return Value(prefix(payload.pv, SUCCESS), payload.backing)
        if source.name == target.name == 'array' and source.size == target.size:
            element = self.adapt(Value(project(value.pv, ELEMENT)), source.elem, target.elem)
            return Value(prefix(element.pv, ELEMENT), value.backing)
        if target.name == 'slice': return self.slice_value(value)
        return value

    def place(self, node):
        if node.kind == 'prefix': return self.place(node.children[0])
        if node.kind == 'name':
            identity = node.attrs.get('binding')
            if identity is None: return None
            self.read[identity] = self.tick
            alias = self.aliases.get(identity)
            if alias is not None: return alias
            value = self.values.get(identity)
            return Place(identity, (), value.backing if value is not None else frozenset())
        if node.kind in {'member', 'index', 'enum_borrow'}:
            parent = self.place(node.children[0])
            if parent is None: return None
            base = node.children[0].attrs['resolved']
            self.read[parent.binding] = self.tick
            backing = parent.backing
            if node.kind == 'member': part = ('field', node.value)
            elif node.kind == 'enum_borrow': part = payload_path(node)
            else:
                part = ELEMENT
                if base.name == 'buffer':
                    value = self.values.get(parent.binding)
                    if value is not None: backing |= slab_at(value.pv, parent.path)
            return Place(parent.binding, parent.path + part, backing)
        return None

    def address(self, node, location=_UNSET):
        """The roots of the storage a node names. location: its place(), when the caller has just taken it."""
        if location is _UNSET:
            # A direct binding's backing and slab are already indexed. An
            # alias still needs the target binding and its projection path.
            if node.kind == 'name' and self.skip_unused_places:
                identity = node.attrs.get('binding')
                if identity is not None and identity not in self.aliases:
                    self.read[identity] = self.tick
                    value = self.values.get(identity, self.empty)
                    if node.attrs.get('resolved', VOID).name in {'buffer', 'ByteBuilder'}:
                        return value.backing | frozenset(value.pv.get(SLAB, ()))
                    return value.backing
            location = self.place(node)
        if location is None:
            # Origins rejects borrowed temporaries. Value projections must not
            # recursively reevaluate themselves while asking for an address.
            if node.kind == 'deref':
                value = self.operand(node.children[0])
                roots = value.backing
                if node.attrs['resolved'].name in {'buffer', 'ByteBuilder'}:
                    roots |= frozenset(value.pv.get(SLAB, ()))
                return roots
            if node.kind in {'member', 'index', 'enum_borrow'}:
                base = self.operand(node.children[0])
                roots = self.address(node.children[0]) | base.backing
                if node.kind == 'index' and node.children[0].attrs['resolved'].name == 'buffer':
                    roots |= frozenset(base.pv.get(SLAB, ()))
                if node.attrs['resolved'].name in {'buffer', 'ByteBuilder'}:
                    part = ('field', node.value) if node.kind == 'member' else payload_path(node) if node.kind == 'enum_borrow' else ELEMENT
                    roots |= slab_at(base.pv, part)
                return roots
            return frozenset()
        self.read[location.binding] = self.tick
        ty = node.attrs.get('resolved', VOID)
        roots = location.backing
        if ty.name in {'buffer', 'ByteBuilder'}:
            value = self.values.get(location.binding)
            if value is not None: roots |= slab_at(value.pv, location.path)
        return roots

    @staticmethod
    def uses_actuals(summary):
        """Effects requiring argument substitution, excluding unconditional facts."""
        return bool(summary.returned or summary.return_backing or summary.stores or summary.borrow_stores
                    or summary.restricted or summary.deferred or summary.releases
                    or summary.allocates_from and summary.allocates_from != _SYSTEM_ALLOCATION)

    def substitute_atoms(self, atoms, actuals):
        result = set()
        for atom in atoms:
            if atom.kind == 'input': result.update(actuals[atom.index].pv.get(atom.path, ()))
            elif atom.kind in {'arena', 'allocator'}: result.update(actuals[atom.index].pv.get(ARENA, ()))
            elif atom.kind == 'backing': result.update(actuals[atom.index].backing)
            else: result.add(atom)
        return frozenset(result)

    def provider_atoms(self, ty, value):
        if ty == _SYSTEM_TYPE: return _SYSTEM_ALLOCATION
        # Only allocator_of an owner that no arena holds names no source: its storage is on the system heap.
        return frozenset(value.pv.get(ARENA, ())) or _SYSTEM_ALLOCATION

    @staticmethod
    def substitute_effects(atoms, providers, actuals):
        result = set()
        for atom in atoms:
            if atom.kind in {'arena', 'allocator'}: result.update(providers[atom.index])
            elif atom.kind == 'input':
                result.update(actuals[atom.index].pv.get(atom.path, ()) or _SYSTEM_ALLOCATION)
            else: result.add(atom)
        return frozenset(result)

    def substitute_pv(self, pv, actuals):
        return {path: roots for path, atoms in pv.items()
                if (roots := self.substitute_atoms(atoms, actuals))}

    def rooted(self, ty):
        """Whether a value of this type can depend on an arena: an owner, or a closure's environment pointer."""
        return self.owns(ty) or self.types.pointer(ty)

    def check_store_order(self, location, atoms, node, ty=None):
        if not self.enforce: return
        for atom in atoms:
            if atom.kind != 'local': continue
            root, destination = atom.index, location.binding
            if self.info[destination]['kind'] == 'parameter':
                self.types.fail(node, ty, 'A local Arena cannot escape through a parameter store',
                                f"A closure in arena {self.info[root]['name']} is stored in {self.info[destination]['name']}, which outlives the arena",
                                made_at(self.info[root]))
            arena_scope, dest_scope = self.scope_of[root], self.scope_of[destination]
            if root >= destination or dest_scope[:len(arena_scope)] != arena_scope:
                space, target = self.info[root]['name'], self.info[destination]['name']
                self.types.fail(node, ty, 'Stored Arena dependencies must precede and outlive their destination owner',
                                f"A closure in arena {space} is stored in {target}, which outlives the arena",
                                f"Make {space} before {target}." if arena_scope == dest_scope else made_at(self.info[root]))

    def store(self, location, pv, node, ty=None):
        if location is None:
            if self.enforce and all_atoms(pv): fail(node, 'Unknown owning store destination',
                                                         hint='An owner cannot be stored through a mut result. Lend the owner or the field itself, as in add(mut target.needs).')
            return
        choice = next((index for index, part in enumerate(location.path) if type(part) is tuple), None)
        if choice is not None:
            for path in location.path[choice]:
                self.store(Place(location.binding, location.path[:choice] + path + location.path[choice + 1:], location.backing), pv, node, ty)
            return
        self.require_index(location.binding)
        self.check_store_order(location, all_atoms(pv), node, ty)
        current = self.values.get(location.binding, self.empty)
        merged = current
        if pv:
            merged = Value(joined(current.pv, prefix(pv, location.path)), current.backing)
            if merged != current:
                self.value_growth += 1
                self.changed(location.binding)
        self.invalidate()
        self.values[location.binding] = merged
        if location.binding in self.parameter_index:
            index = self.parameter_index[location.binding]
            if self.params[index].attrs['mutable']:
                key = (index, location.path)
                self.found.stores[key] = joined(self.found.stores.get(key, {}), pv)
        self.annotate(location.binding, self.nodes[location.binding])

    def replace(self, left, node):
        """Record the Arena roots of the owner an owning field replacement destroys.

        The old owner dies at the assignment, after the new owner is evaluated
        and before it is stored. Its storage may come from any Arena the place
        has held, so the roots are the joined provenance at that path; the
        cleanup verifier requires each of them to be live at this point.
        """
        location = self.place(left)
        if location is None: return
        old = all_atoms(at(self.values.get(location.binding, self.empty).pv, location.path))
        if location.binding in self.parameter_index: self.found.releases |= frozenset(old)
        self.mark_replaced(node, old)

    def mark_replaced(self, node, atoms):
        roots = self.concrete_roots(atoms)
        if not (self.enforce and roots): return
        if not self.export_effects: self.cleanup_functions.add(self.function_node.value)
        node.attrs['replaced_arena_roots'] = sorted(set(node.attrs.get('replaced_arena_roots', ())) | roots)

    def expr(self, node, arena_operand=False, constructor=False):
        value = self._expr(node, arena_operand, constructor)
        if self.enforce and value.pv and node.kind not in _PLACE_KINDS and self.owns(node.attrs.get('resolved', VOID)):
            roots = self.concrete_roots(all_atoms(value.pv))
            if roots:
                if not self.export_effects: self.cleanup_functions.add(self.function_node.value)
                node.attrs['arena_value_roots'] = sorted(set(node.attrs.get('arena_value_roots', ())) | roots)
        return value

    def _expr(self, node, arena_operand=False, constructor=False):
        ty, kind = node.attrs.get('resolved', VOID), node.kind
        if kind == 'name':
            if ty.name in AUTHORITY_TYPES and not arena_operand and self.enforce:
                fail(node, 'Allocation authorities may only be direct mutable arguments')
            if ty.name in AUTHORITY_TYPES and self.defer_mode and self.enforce:
                fail(node, 'Allocation authorities cannot be captured in deferred operations')
            if ty.name == 'Arena' and not arena_operand and self.enforce:
                fail(node, 'Arena may only be used as a direct mutable argument')
            identity = node.attrs.get('binding')
            self.read[identity] = self.tick
            if identity in self.aliases:
                location = self.aliases[identity]
                self.read[location.binding] = self.tick
                value = Value(at(self.values.get(location.binding, self.empty).pv, location.path), location.backing)
            else: value = self.values.get(identity) or self.empty
            self.observe(value)  # Deferred reads use the place's backing too.
            if self.enforce and arena_operand and self.ir.task_functions:
                self.call_allocators[id(node)] |= {(self.function_node.value, atom) for atom in value.atoms()}
            # Binding updates replace Values rather than mutating them.
            if not value.backing or ty.name == 'slice' or borrowed_type(ty): return value
            return Value(value.pv) if value.pv else self.empty
        if kind == 'deref':
            value = self.operand(node.children[0])
            # Value reads copy scalars/arrays; taking this place's address below
            # separately retains the reference's backing storage.
            return self.observe(Value(value.pv)) if value.pv else self.empty
        if kind == 'prefix':
            child = node.children[0]
            if node.value == 'move' and child.attrs.get('resolved', VOID).name in AUTHORITY_TYPES and self.enforce:
                fail(node, 'Arena cannot be moved')
            value = self.expr(child, arena_operand=arena_operand, constructor=constructor)
            if node.value == 'ref': return self.observe(Value(value.pv, value.backing | self.address(child)))
            if node.value == 'try':
                return self.observe(Value(project(value.pv, SUCCESS), value.backing) if value.pv else value)
            if node.value in {'move', 'mut'}: return value
            return self.empty
        if kind == 'call': return self.observe(self.call(node, constructor))
        if kind == 'member':
            if self.enforce and ty == _ARENA_TYPE:
                fail(node, 'Unpack a hosted Arena by consuming the whole record')
            base = self.operand(node.children[0])
            return self.observe(Value(project(base.pv, ('field', node.value)))) if base.pv and self.rooted(ty) else self.empty
        if kind == 'index':
            base = self.operand(node.children[0]); self.expr(node.children[1])
            return self.observe(Value(project(base.pv, ELEMENT))) if base.pv and self.rooted(ty) else self.empty
        if kind in {'enum_take', 'enum_borrow'}:
            value = self.operand(node.children[0])
            if node.attrs['tag'] == 'value': return self.observe(Value(project(value.pv, SUCCESS), value.backing))
            return self.observe(Value(at(value.pv, payload_path(node)), self.address(node) if kind == 'enum_borrow' else frozenset()))
        if kind == 'slice':
            base_value = self.expr(node.children[0])
            for c in node.children[1:]: self.expr(c)
            return self.observe(self.slice_value(base_value, self.address(node.children[0])))
        if kind == 'binary' and node.value == 'catch':
            left = self.expr(node.children[0]); right = self.expr(node.children[1])
            payload = self.adapt(Value(project(left.pv, SUCCESS), left.backing), node.children[0].attrs['resolved'].elem, ty)
            fallback = self.adapt(right, node.children[1].attrs['resolved'], ty)
            return self.observe(Value(joined(payload.pv, fallback.pv), payload.backing | fallback.backing))
        if kind == 'record':
            pv = {}
            fields = self.field_types.get(ty.name)
            if fields is None:
                fields = self.field_types[ty.name] = {f.value: f.attrs['type'] for f in self.ir.records[ty.name].children}
            for name, child in node.attrs['fields'].items():
                hosted = fields[name] == _ARENA_TYPE
                if hosted and self.enforce and not self.fresh_hosted(child):
                    fail(child, 'Arena fields require fresh hosted storage')
                value = self.adapt(self.expr(child, constructor=hosted), child.attrs['resolved'], fields[name])
                # Different fields cannot contribute to the same path.
                for path, atoms in value.pv.items():
                    if atoms: pv[('field', name) + path] = frozenset(atoms)
            return self.observe(Value(pv) if pv else self.empty)
        if kind == 'variant':
            value = self.expr(node.children[0]) if node.children else self.empty
            if node.children:
                payload = self.ir.records[ty.name].children[node.attrs['tag'] - 1].attrs['type']
                value = self.adapt(value, node.children[0].attrs['resolved'], payload)
            return self.observe(Value(prefix(value.pv, ('variant', node.attrs['tag']))))
        if kind == 'array':
            # All elements share one path. Accumulate in private sets and
            # freeze once, without rejoining every earlier element.
            roots = {}
            for child in node.children:
                value = self.adapt(self.expr(child), child.attrs["resolved"], ty.elem)
                for path, atoms in value.pv.items():
                    if not atoms: continue
                    held = roots.get(path)
                    if held is None: roots[path] = set(atoms)
                    else: held.update(atoms)
            if not roots: return self.observe(self.empty)
            return self.observe(Value({ELEMENT + path: frozenset(atoms) for path, atoms in roots.items()}))
        if kind == 'cast' and node.attrs.get('raw_slice'):
            # A c.slice_from view addresses C memory, never an arena.
            for child in node.children: self.expr(child)
            return self.empty
        for child in node.children: self.expr(child)
        if 'fields' in node.attrs:
            for child in node.attrs['fields'].values(): self.expr(child)
        if self.enforce and (self.owns(ty) or ty.name == "slice"):
            fail(node, f"Missing owner transfer rule for expression {kind}")
        return self.empty

    def fresh_hosted(self, node):
        """A successful factory result has no borrower or live allocations."""
        if node.kind != 'prefix' or node.value != 'try' or node.children[0].kind != 'call':
            return False
        call = node.children[0]
        if call.children[0].value == 'arena':
            return True
        fn = self.ir.functions.get(self.ir.call_parts(call)[0])
        return (fn is not None and fn.attrs['return'].name == 'error'
                and fn.attrs['return'].elem == _ARENA_TYPE)

    def call(self, node, constructor=False):
        if node.attrs.get('indirect'):
            # A function value takes and returns only scalars and EnvPtr (E711),
            # and closure_env_read is read-only, so the callee can neither store
            # nor return rooted storage: the call observes its operands only.
            for operand in node.children: self.expr(operand)
            return self.empty
        name, args = self.ir.call_parts(node)
        if name in self.ir.foreign_functions:
            for arg in args: self.expr(arg)
            self.found.unknown_foreign = True
            return self.empty
        if name == 'system_allocator':
            if self.enforce and not constructor: fail(node, 'system_allocator must be immediately bound to a local authority')
            self.found.constructs |= frozenset({'system'})
            return self.empty
        if name == 'allocator_of':
            if self.enforce and not constructor: fail(node, 'allocator_of must be immediately bound to a local authority')
            owner = self.expr(args[0].children[0])
            value = Value({ARENA: frozenset(owner.pv.get(SLAB, ()))})
            self.found.allocates_from |= self.provider_atoms(node.attrs['resolved'], value)
            return value
        if name in _SOURCED_INTRINSICS:
            source = args[0].children[0]
            if self.enforce and source.kind != 'name': fail(node, 'Allocator source must be a direct mutable authority name')
            value = self.expr(source, arena_operand=True)
            self.found.allocates_from |= self.provider_atoms(source.attrs['resolved'], value)
            if name not in {'allocator_read_stdin', 'os.args'}:
                for index, arg in enumerate(args[1:], 1):
                    if index != TYPE_OPERAND_POSITIONS.get(name): self.expr(arg)
            return Value(prefix({SLAB: value.pv.get(ARENA, frozenset())}, SUCCESS))
        if name in {'arena', 'arena_from_slice', 'arena_from_address', 'native_allocator'}:
            self.found.constructs |= frozenset({'fixed' if name in {'arena_from_slice', 'arena_from_address'} else 'native' if name == 'native_allocator' else 'hosted'})
            if self.enforce and not constructor: fail(node, 'arena must be immediately bound with try to a local Arena')
            if name != "native_allocator":
                for arg in args: self.expr(arg)
            return self.empty
        if name == 'byte_builder.with_capacity_in':
            target = args[0].children[0]
            if self.enforce and target.kind != 'name':
                fail(node, 'Arena allocation requires a direct local or parameter name')
            arena = self.expr(target, arena_operand=True)
            self.found.allocates_from |= self.provider_atoms(_ARENA_TYPE, arena)
            self.expr(args[1])
            return Value(prefix({SLAB: arena.pv.get(ARENA, frozenset())}, SUCCESS))
        if name in ARENA_INTRINSICS:
            place = args[0].children[0]
            if self.enforce and (place.kind != 'name' or self.info[place.attrs['binding']]['type'] != _ARENA_TYPE):
                fail(node, 'Arena operations require a direct local or parameter name')
            value = self.expr(place, arena_operand=True)
            if name == 'arena_reserve':
                self.found.allocates_from |= self.provider_atoms(_ARENA_TYPE, value)
                self.expr(args[2])
                return Value(prefix({SLAB: value.pv.get(ARENA, frozenset())}, SUCCESS))
            if name == 'arena_reset' and self.enforce:
                if not self.export_effects: self.cleanup_functions.add(self.function_node.value)
                if node is not self.reset_statement or place.attrs['binding'] not in self.local_arenas:
                    fail(node, 'arena_reset must be standalone on a directly constructed local Arena')
            return self.empty
        if name in BUFFER_MUTATION_INTRINSICS:
            target = args[0].children[0]
            self.expr(target)
            location = self.place(target)
            if location: self.read[location.binding] = self.tick
            # Snapshot before evaluating later operands. Only operations
            # returning an element need its provenance. Growth only reads
            # the slab and must not walk every nested owner in the buffer.
            if name in _BUFFER_GROWTH:
                slab = slab_at(self.values.get(location.binding, self.empty).pv, location.path) if location else ()
            if name in {'buffer.pop', 'buffer.replace', 'buffer.swap_remove'}:
                old = at(self.values.get(location.binding, self.empty).pv, location.path + ELEMENT) if location else {}
            operands = [self.expr(arg) for arg in args[1:]]
            if name in _BUFFER_GROWTH:
                self.found.allocates_from |= slab or _SYSTEM_ALLOCATION
            if name in {'buffer.push', 'buffer.replace'}:
                incoming = operands[0] if name == 'buffer.push' else operands[1]
                offered = args[1] if name == 'buffer.push' else args[2]
                incoming = self.adapt(incoming, offered.attrs['resolved'], target.attrs['resolved'].elem)
                self.store(Place(location.binding, location.path + ELEMENT, location.backing) if location else None, incoming.pv, node, offered.attrs['resolved'])
            if name == 'buffer.pop': return Value(prefix(old, SUCCESS))
            if name in {'buffer.replace', 'buffer.swap_remove'}: return Value(old)
            return self.empty
        fn = self.ir.functions.get(name)
        if fn:
            result = fn.attrs['return']
            if self.enforce and not constructor and result.name == 'error' and result.elem == _ARENA_TYPE:
                fail(node, 'Bind a fresh hosted arena with try or transfer it directly')
            summary = self.summaries[name]
            # Read the current summary on each visit: a recursive component
            # can acquire effects between rounds. Even a callee with no
            # effects can pass a borrow back or participate in a task.
            origins = fn.attrs.get('return_origins', ())
            if origins and not (node.attrs['resolved'].name == 'slice' or borrowed_type(node.attrs['resolved'])):
                origins = ()
            track = self.enforce and self.ir.task_functions
            collect = track or origins or self.uses_actuals(summary)
            actuals = [] if collect else None
            places = [] if summary.stores or summary.borrow_stores else None
            # A system allocation has no parameter to substitute. Propagate
            # it even if the rest of the summary needs no argument values.
            if summary.allocates_from == _SYSTEM_ALLOCATION:
                self.found.allocates_from |= _SYSTEM_ALLOCATION
                providers = None
            else:
                providers = [] if summary.allocates_from else None
            for param, arg in zip(fn.attrs['params'], args):
                actual = arg.children[0] if param.attrs['mutable'] else arg
                is_arena = param.attrs['type'].name in AUTHORITY_TYPES
                if self.enforce and is_arena and actual.kind != 'name': fail(arg, 'Arena arguments require a direct name')
                value = self.expr(actual, arena_operand=is_arena)
                # expr stamps reads of names and their aliases at this
                # tick. A direct loan needs no second lookup when its
                # backing is unused. Keep projection addresses since they
                # may revisit an operand, even for an effect-free callee.
                if not collect and self.skip_unused_places:
                    if actual.kind == 'name': continue
                    if actual.kind == 'deref':
                        # A lowered ref name already took the address in
                        # expr. No projection or store can intervene here.
                        loan = actual.children[0]
                        if loan.kind == 'prefix' and loan.value == 'ref' and loan.children[0].kind == 'name':
                            continue
                lent = param.attrs['mutable'] or param.attrs.get('readonly') or param.attrs['type'].name == 'slice'
                location = _UNSET
                if places is not None or not self.skip_unused_places or (lent and actual.kind != 'name'):
                    location = self.place(actual)
                if lent:
                    roots = self.address(actual, location)
                    if collect and roots and not roots.issubset(value.backing):
                        value = Value(value.pv, value.backing | roots)
                if not collect: continue
                value = self.adapt(value, actual.attrs.get('resolved', VOID), param.attrs['type'])
                actuals.append(value)
                if places is not None: places.append(location)
                if providers is not None:
                    providers.append(self.provider_atoms(actual.attrs["resolved"], value) if is_arena else frozenset())
            self.found.unknown_foreign |= summary.unknown_foreign
            self.found.constructs |= summary.constructs
            if not collect: return self.empty
            if track:
                for index, (param, value) in enumerate(zip(fn.attrs['params'], actuals)):
                    atoms = {(self.function_node.value, atom) for atom in value.atoms()}
                    self.received[name, index] |= atoms
                    for atom in atoms: self.passed_at[self.function_node.value].setdefault((name, index, atom), node)
                    if param.attrs['mutable'] or not (param.attrs.get('readonly') or param.attrs['type'].name == 'slice'):
                        self.call_allocators[id(node)] |= atoms
                    elif 'task_spawn' in node.attrs: self.call_reads[id(node)] |= atoms
            if providers is not None:
                self.found.allocates_from |= self.substitute_effects(summary.allocates_from, providers, actuals)
            if summary.restricted:
                restricted = self.substitute_atoms(summary.restricted, actuals)
                self.found.restricted |= restricted
                if self.enforce and any(a.kind in {'local', 'arena'} for a in restricted):
                    fail(node, 'Rooted arguments reach an unsupported alias or iteration authority')
            if summary.deferred:
                deferred = self.substitute_atoms(summary.deferred, actuals)
                self.found.deferred |= deferred
            if summary.releases:
                # The call destroys replaced owners reached through its arguments.
                released = self.substitute_atoms(summary.releases, actuals)
                self.found.releases |= frozenset(a for a in released if a.kind == 'input')
                self.mark_replaced(node, released)
            if summary.deferred and self.enforce and any(a.kind in {'local', 'arena'} for a in deferred):
                fail(node, 'Rooted arguments cannot reach a deferred operation')
            for (index, path), pv in summary.stores.items():
                target = places[index]
                substituted = self.substitute_pv(pv, actuals)
                self.store(Place(target.binding, target.path + path, target.backing) if target else None, substituted, node, fn.attrs['params'][index].attrs['type'])
            for index, atoms in summary.borrow_stores.items():
                roots = self.substitute_atoms(atoms, actuals)
                if self.enforce and any(a.kind in {'local', 'arena'} for a in roots):
                    fail(node, 'Rooted slice redirection through helpers is not supported')
                target = places[index]
                if target and target.binding in self.parameter_index:
                    pindex = self.parameter_index[target.binding]
                    self.found.borrow_stores[pindex] = self.found.borrow_stores.get(pindex, frozenset()) | roots
            backing = self.substitute_atoms(summary.return_backing, actuals) if summary.return_backing else frozenset()
            for index in origins:
                if index >= 0: backing |= actuals[index].backing
            if not summary.returned and not backing: return self.empty
            return Value(self.substitute_pv(summary.returned, actuals) if summary.returned else {}, backing)
        # Intrinsic summaries. These calls never store owning arguments into
        # unknown destinations; constructors allocate in the default domain.
        if name in _DEFAULT_CONSTRUCTORS:
            self.found.allocates_from |= _SYSTEM_ALLOCATION
        values = [self.expr(arg) for arg in expression_children(node)]
        if name in _BUILDER_GROWTH:
            self.found.allocates_from |= frozenset(values[0].pv.get(SLAB, ())) or _SYSTEM_ALLOCATION
        if name == 'view': return self.slice_value(values[0], self.address(args[0]))
        if name == 'byte_builder.into_bytes': return Value({SLAB: values[0].pv.get(SLAB, frozenset())})
        if name == 'closure_env_address':
            # The word points into the buffer's storage: keep its slab and
            # the buffer's own backing so a reset still sees it live.
            slab = frozenset(values[0].pv.get(SLAB, ()))
            return Value({SLAB: slab}, values[0].backing | self.address(args[0]) | slab)
        if name == 'closure_env_read': return Value(values[0].pv, values[0].backing | frozenset(values[0].pv.get(SLAB, ())))
        if name not in _NO_OWNER_EFFECT_INTRINSICS and self.enforce: fail(node, f'Missing owner effect summary for {name}')
        return self.empty

    def block(self, body):
        for node in body:
            self.invalidate()
            self.reset_statement = node.children[0] if node.kind == 'expr' else None
            if node.kind == 'bind':
                identity, ty, init = node.attrs['binding'], node.attrs['resolved'], node.children[0]
                if ty.name in {'Arena', 'NativeAllocator'}:
                    call = (init.children[0] if init.kind == 'prefix' and init.value == 'try'
                            and init.children[0].kind == 'call' else None)
                    origin = call.children[0].value if call else None
                    # A destructured immutable field cannot have made any carves.
                    # Activate it once, then use the normal local lifetime checks.
                    unpacked = (ty.name == 'Arena' and init.kind == 'prefix' and init.value == 'move'
                                and init.children[0].kind == 'name'
                                and init.children[0].attrs.get('binding') in self.packed_arenas)
                    region = origin in {'arena_from_slice', 'arena_from_address'}
                    direct = (region or self.fresh_hosted(init) if ty.name == 'Arena'
                              else origin == 'native_allocator' and node.attrs.get('mutable'))
                    if self.enforce and (node.attrs.get('borrow_alias') or not (direct or unpacked)):
                        fail(node, 'Arena must be directly constructed with try; aliases and copies are forbidden')
                    if unpacked:
                        self.expr(init.children[0], arena_operand=True)
                    else:
                        self.expr(init, constructor=direct)
                    self.local_arenas.add(identity)
                    self.info[identity]['arena_kind'] = 'region' if region else 'native' if ty.name == 'NativeAllocator' else 'hosted'
                    node.attrs['arena_kind'] = self.info[identity]['arena_kind']
                    if region and call.children[0].value == 'arena_from_address':
                        # Memory the embedder owns: no Crank binding backs it.
                        self.info[identity]['arena_device_region'] = True
                    if region and call.children[0].value == 'arena_from_slice':
                        backing = call.children[1].children[0]
                        source = backing.attrs.get('binding')
                        self.require_index(identity)
                        source_node = self.nodes.get(source)
                        valid = (backing.kind == 'name' and source is not None
                                 and self.info[source]['kind'] == 'local'
                                 and source_node is not None and source_node.kind == 'bind'
                                 and source_node.attrs.get('mutable')
                                 and not source_node.attrs.get('borrow_alias'))
                        if self.enforce and not valid:
                            fail(call, 'Fixed-region backing must be a direct mutable local byte array')
                        if valid:
                            parent_scope, arena_scope = self.scope_of[source], self.scope_of[identity]
                            if self.enforce and (source >= identity or arena_scope[:len(parent_scope)] != parent_scope):
                                fail(call, 'Fixed-region backing must precede and outlive its Arena')
                            self.info[identity].setdefault('origins', set()).add(source)
                            if not self.export_effects: self.region_functions.add(self.function_node.value)
                            self.info[identity]['arena_backing_binding'] = source
                            node.attrs['arena_backing_binding'] = source
                            call.attrs['arena_backing_binding'] = source
                            source_node.attrs['arena_backing_storage'] = True
                            self.info[source]['arena_backing_storage'] = True
                    value = Value({ARENA: frozenset({Atom('local', identity)})})
                elif ty == _SYSTEM_TYPE:
                    direct = init.kind == 'call' and init.children[0].value == 'system_allocator' and not node.attrs.get('borrow_alias')
                    if self.enforce and not direct: fail(node, 'SystemAllocator must be constructed directly; authority aliases and copies are forbidden')
                    self.expr(init, constructor=direct)
                    value = Value()
                elif ty == _ALLOCATOR_TYPE:
                    direct = init.kind == 'call' and init.children[0].value == 'allocator_of' and not node.attrs.get('borrow_alias')
                    if not direct: fail(node, 'An Allocator is a mut parameter or the result of allocator_of; aliases and copies are forbidden')
                    value = self.expr(init, constructor=True)
                else:
                    value = self.expr(init)
                    if ty.name == 'slice': value = self.slice_value(value, self.address(init))
                    else: value = self.adapt(value, init.attrs.get('resolved', VOID), ty)
                    if node.attrs.get('borrow_alias'):
                        location = self.place(init)
                        roots = value.atoms() | set(self.address(init))
                        if location is None or node.attrs.get('mutable'):
                            # Only enum_lowering emits borrow_alias binds (the
                            # scrutinee and payload of a match borrow), and the
                            # checker binds both immutable. A read-only alias of
                            # a known place is recorded as that place, so every
                            # read refreshes the owner's liveness and any store,
                            # return or deferred use is charged to the owner, as
                            # for a read-only iteration binding. An unplaced or
                            # mutable alias cannot be attributed and stays
                            # restricted.
                            self.found.restricted |= frozenset(roots)
                            if self.enforce and any(a.kind in {'local', 'arena'} for a in roots): fail(node, 'Rooted alias bindings require a checked authority model')
                        if location: self.alias(identity, location)
                        value = Value(value.pv, value.backing | self.address(init))
                self.bind(identity, value, node)
            elif node.kind == 'destructure':
                value = self.expr(node.children[0])
                layouts = node.children[0].attrs.get('layouts')
                if layouts: held = self.operand(node.children[0].children[0]).pv
                for index, binding in enumerate(node.attrs['bindings']):
                    if binding.attrs['type'] == _ARENA_TYPE:
                        self.packed_arenas.add(binding.attrs['binding'])
                    field_pv = (project(value.pv, ('field', binding.attrs['field'])) if not layouts else
                                joined(*(project(held, ('variant', tag) + (() if fields[index] is None else ('field', fields[index])))
                                         for tag, _, fields, _ in layouts)))
                    self.bind(binding.attrs['binding'], Value(field_pv), binding)
            elif node.kind == 'return':
                result = self.function_node.attrs['return']
                hosted = result.name == 'error' and result.elem == _ARENA_TYPE
                if hosted and self.enforce and not self.fresh_hosted(node.children[0]):
                    fail(node, 'Return a fresh hosted arena with try')
                value = self.expr(node.children[0], constructor=hosted) if node.children else Value()
                source = node.children[0].attrs['resolved'] if node.children else VOID
                if result.name == 'slice' and node.children:
                    value = self.slice_value(value, self.address(node.children[0]))
                else:
                    value = self.adapt(value, source, result)
                if self.enforce and any(a.kind == 'local' for a in value.atoms()):
                    space = self.info[min(a.index for a in value.atoms() if a.kind == 'local')]
                    self.types.fail(node, source, 'Returned storage cannot outlive its local Arena',
                                    f"A closure in arena {space['name']} is returned, but the arena ends with this function", made_at(space))
                self.found.returned = joined(self.found.returned, value.pv)
                self.found.return_backing |= value.backing
            elif node.kind == 'assign':
                left, right = node.children
                self.expr(left); value = self.expr(right)
                if node.attrs.get('replaces_owner'): self.replace(left, node)
                if left.kind == 'name' and 'moves' in self.info[left.attrs['binding']]:
                    # mut rest: []T keeps what every assignment showed, as a let binding keeps its own.
                    self.bind(left.attrs['binding'], self.slice_value(value, self.address(right)), node)
                elif left.attrs['resolved'].name == 'slice':
                    roots = value.backing | self.address(right)
                    location = self.place(left)
                    if self.enforce and any(a.kind in {'local', 'arena'} for a in roots): fail(node, 'Rooted slice redirection is not supported')
                    if location and location.binding in self.parameter_index:
                        index = self.parameter_index[location.binding]
                        self.found.borrow_stores[index] = self.found.borrow_stores.get(index, frozenset()) | roots
                elif value.pv: self.store(self.place(left), value.pv, node, right.attrs['resolved'])
            elif node.kind == 'defer':
                old = self.defer_mode; self.defer_mode = True
                self.expr(node.children[0]); self.defer_mode = old
                self.invalidate()
                if self.enforce and any(a.kind in {'local', 'arena'} for a in self.found.deferred):
                    fail(node, 'Deferred operations cannot carry Arena or rooted storage')
            elif node.kind in {'for', 'while'}:
                source = self.expr(node.children[0]) if node.kind == 'for' else Value()
                if node.kind == 'for':
                    roots = source.atoms() | set(self.address(node.children[0]))
                    borrowed = node.attrs['mutable'] or node.attrs.get('borrow_alias')
                    if borrowed:
                        # Existing frontend/origin checks grant this loop its
                        # exclusive element authority. Normalize it to the
                        # original owner so reads and helper stores cannot hide
                        # provenance behind the iteration binding.
                        parent = self.place(node.children[0])
                        if parent is not None:
                            self.alias(node.attrs['binding'], Place(parent.binding, parent.path + ELEMENT, self.address(node.children[0])))
                        elif not node.attrs['mutable']:
                            # Readonly computed slices need no writable authority;
                            # their child PV and backing are carried by the alias.
                            pass
                        else:
                            self.found.restricted |= frozenset(roots)
                            if self.enforce and (roots or self.owns(node.children[0].attrs['resolved'].elem)):
                                fail(node, 'Cannot normalize an owning or rooted iteration authority')
                    self.bind(node.attrs['binding'], Value(project(source.pv, ELEMENT), source.backing | self.address(node.children[0]) if borrowed else frozenset()), node)
                for attempt in range(MAX_PATHS):
                    before = self.value_version()
                    self.tick += 1; opened = self.tick
                    self.invalidate()
                    if node.kind == 'while': self.expr(node.children[0])
                    self.block(node.attrs['body'])
                    if self.settled(opened, attempt) or before == self.value_version(): break
                else: fail(node, 'Owner loop provenance exceeds the bounded work budget', 'E183')
                continue
            else:
                for child in node.children: self.expr(child)
            attrs = node.attrs
            if 'body' in attrs: self.block(attrs['body'])
            if 'else' in attrs: self.block(attrs['else'])

    def value_version(self):
        """A pass can compare its starting state without copying every binding.

        After parameter setup only bind and store write values. They never
        remove a key, and joining can only add provenance or backing roots.
        Count growth of existing values and the domain separately so even
        the first binding of a rootless value changes the version. An alias
        can invalidate a read but does not itself change this dictionary.
        """
        return len(self.values) + self.value_growth

    def settled(self, opened, attempt):
        """Whether the pass opened at this tick proves its own fixed point.

        Binding state only grows by joins, so a replay differs from the pass
        it repeats only where it reads a binding that changed after the pass
        read it. Without such a read the confirming replay is a no-op. The
        last budgeted pass still has to confirm, keeping the work bound exact.
        """
        self.passes += 1
        if self.skip_settled_passes and self.stale < opened and attempt + 1 < MAX_PATHS: return True
        self.replays += 1
        return False

    def check_budget(self, function):
        weight = 0
        for value in self.values.values():
            weight += len(value.backing)
            if value.pv: weight += len(value.pv) + sum(map(len, value.pv.values()))
        for pv in (self.found.returned, *self.found.stores.values()):
            weight += len(pv) + sum(map(len, pv.values()))
        weight += len(self.found.return_backing) + len(self.found.deferred) + len(self.found.restricted) + len(self.found.allocates_from) + len(self.found.constructs)
        weight += sum(len(atoms) for atoms in self.found.borrow_stores.values())
        if weight > MAX_PATHS * 8:
            fail(function, 'Owner provenance exceeds the bounded root/effect budget', 'E183')

    def parameter_value(self, index, param):
        """Input atoms name a parameter position, never a particular function.

        Reuse the initial value for matching signatures within this analysis.
        A later store replaces the binding, leaving its initial value intact.
        """
        ty = param.attrs['type']
        lent = bool(param.attrs.get('mutable') or param.attrs.get('readonly'))
        key = index, ty, lent
        value = self.parameter_values.get(key)
        if value is not None: return value
        if ty.name in {'Arena', 'NativeAllocator', 'Allocator'}:
            kind = 'allocator' if ty.name == 'Allocator' else 'arena'
            value = Value({ARENA: frozenset({Atom(kind, index)})})
        else:
            paths = self.shape(ty, param)
            backed = lent or ty.name == 'slice' or borrowed_type(ty)
            if not paths and not backed:
                value = self.empty
            else:
                pv = {path: frozenset({Atom('input', index, path)}) for path in paths}
                backing = frozenset({Atom('backing', index)}) if backed else frozenset()
                value = Value(pv, backing)
        self.parameter_values[key] = value
        return value

    def function(self, function):
        self.function_runs += 1
        self.function_node, self.params = function, function.attrs['params']
        self.parameter_index = {p.attrs['binding']: i for i, p in enumerate(self.params)}
        self.packed_arenas = set()
        self.values, self.aliases, self.local_arenas = {}, {}, set()
        self.value_growth = 0
        self.found, self.defer_mode, self.reset_statement = Summary(), False, None
        self.read, self.tick, self.stale = {}, 0, 0
        self.operands, self.epoch = {}, 0
        for index, param in enumerate(self.params):
            identity = param.attrs['binding']
            self.values[identity] = self.parameter_value(index, param)
            self.annotate(identity, param)
        # Defers capture bindings, not immutable owner snapshots. Replaying the
        # body to a value-state fixed point conservatively analyzes every defer
        # against roots that its captured containers can acquire before any exit.
        for attempt in range(MAX_PATHS):
            before = self.value_version()
            self.tick += 1; opened = self.tick
            self.invalidate()
            self.block(function.children)
            self.check_budget(function)
            if self.settled(opened, attempt) or before == self.value_version(): break
        else: fail(function, 'Owner/deferred provenance exceeds the bounded work budget', 'E183')
        return self.found

    def enforced(self, name, faults):
        """Run one function with enforcement, recording rather than raising its rejection.

        A rejected run stops early, so the summary comes from a plain rerun; a
        budget fault there still raises at once, as in the unfolded schedule.
        """
        fn = self.ir.functions[name]
        self.enforce, self.passed_at[name] = True, {}
        try:
            found = self.function(fn)
            faults.pop(name, None)
            return found
        except Fault as fault:
            faults[name] = fault
        finally:
            self.enforce = False
        return self.function(fn)

    def converge(self, callers, graph, functions):
        """Summaries to a fixed point, with each function's enforcement folded in.

        Components run callees first. Whenever the summary of a callee grows, its
        callers in the component run again, so the last run of each function saw
        only final summaries: that is its enforcement run, and it replaces what
        an earlier one rejected. Rejections are raised after every summary
        converges, first in definition order, as before the fold.
        """
        run = (lambda name: self.enforced(name, faults)) if self.fold_enforcement else (lambda name: self.function(self.ir.functions[name]))
        faults, updates = {}, 0
        for component in scc_order(functions, graph):
            if component[0] in self.ir.imported: continue
            pending, queued = deque(component), set(component)
            while pending:
                name = pending.popleft(); queued.remove(name)
                if self.summaries[name].grow(run(name)):
                    updates += 1
                    if updates > MAX_UPDATES: fail(self.ir.functions[name], 'Owner summary fixed point exceeds the bounded work budget', 'E183')
                    for caller in component:
                        if caller in callers[name] and caller not in queued: pending.append(caller); queued.add(caller)
            if not self.fold_enforcement:
                for name in component: self.enforced(name, faults)
        try:
            for name in functions:
                if name in faults: raise faults[name]
        finally: faults.clear()  # else this frame and the traceback of the fault hold each other
        self.enforce = True
        self.ir.analysis_stats['owner_summary_updates'] = updates

    def run(self):
        records, known = self.ir.records, {}

        def contains(ty):
            """contains_arena() of a type, walked once for all the declarations that name it."""
            if ty.elem is None and not ty.args and ty.name not in records: return ty.name in AUTHORITY_TYPES
            found = known.get(ty)
            if found is None: found = contains_arena(ty, records, known=known)
            return found
        for record in records.values():
            for f in record.children:
                if record.kind == 'type' and f.attrs['type'] == _ARENA_TYPE:
                    continue
                if contains(f.attrs['type']): fail(f, 'Arena cannot be contained')
        callers, graph = defaultdict(set), {}
        for name, fn in self.ir.functions.items():
            result = fn.attrs['return']
            payload = result.elem if result.name == 'error' else result
            if contains(result) and not (
                    result.name == 'error' and payload == _ARENA_TYPE or payload.name in self.ir.records):
                fail(fn, 'Arena cannot be returned')
            for p in fn.attrs['params']:
                if contains(p.attrs['type']) and (p.attrs['type'].name not in AUTHORITY_TYPES or not p.attrs['mutable']): fail(p, 'Arena parameters must be direct mutable borrows')
            graph[name] = self.summary_callees(name)
            for callee in graph[name]: callers[callee].add(name)
        self.converge(callers, graph, self.ir.functions)
        for name, fn in self.ir.functions.items():
            summary = self.summaries[name]
            if name not in self.ir.imported: summary.checked = True
            if not self.export_effects: continue
            fn.attrs['owner_effects'] = {'checked': True, 'return_pv': describe(summary.returned),
                'return_backing': describe({(): summary.return_backing}),
                'stores': [{'parameter': i, 'path': list(path), 'pv': describe(pv)} for (i, path), pv in sorted(summary.stores.items())],
                'borrow_stores': [{'parameter': i, 'roots': describe({(): atoms})} for i, atoms in sorted(summary.borrow_stores.items())],
                'deferred': describe({(): summary.deferred}), 'restricted': describe({(): summary.restricted})}
            fn.attrs['allocator_effects'] = {
                'checked': True,
                'allocates_from': [dict(kind=atom.kind, index=atom.index, **({'path': list(atom.path)} if atom.path else {}))
                                   for atom in sorted(summary.allocates_from, key=lambda a: (a.kind, a.index, a.path))],
                'constructs': sorted(summary.constructs),
            }
            if summary.unknown_foreign:
                fn.attrs['allocator_effects']['unknown_foreign'] = True
            arena_params = {a.index for a in all_atoms(summary.returned) if a.kind in {'arena', 'allocator'}}
            if arena_params: fn.attrs['arena_return_params'] = sorted(arena_params)


def needs_arena_provenance(ir):
    """Whether any foreign/provider declaration, authority type or intrinsic occurs.

    One traversal of the runtime operands (expression_children) answers every
    question; leaf types need no structural walk.
    """
    if ir.native_providers or ir.foreign_functions:
        return True
    # A module can pass an allocator effect through a plain scalar call.
    # Only the provider sees the intrinsic or foreign declaration itself.
    allocating = set() if hasattr(ir, '_summary_default_allocation') else None
    for name, imported in ir.imported.items():
        memory = imported.memory
        if memory.constructs or memory.unknown_foreign:
            return True
        if memory.allocates_from:
            # Like a direct default allocation, a system-only effect belongs in
            # summaries but does not enable arena marks in the whole program.
            if any(atom.kind != 'system' for atom in memory.allocates_from): return True
            if allocating is not None: allocating.add(name)

    def authority(ty):
        if ty.elem is None and not ty.args:
            return ty.name in AUTHORITY_TYPES
        return contains_arena(ty, {})

    if any(authority(f.attrs['type']) for record in ir.records.values() for f in record.children):
        return True
    intrinsics = ARENA_INTRINSICS | ALLOCATOR_INTRINSICS
    for name, fn in ir.functions.items():
        if authority(fn.attrs['return']) or any(authority(p.attrs['type']) for p in fn.attrs['params']):
            return True
        pending = [fn]
        pop, extend = pending.pop, pending.extend
        while pending:
            node = pop()
            attrs = node.attrs
            ty = attrs.get('resolved')
            if type(ty) is Ty and authority(ty):
                return True
            ty = attrs.get('type')
            if type(ty) is Ty and authority(ty):
                return True
            if node.kind == 'call':
                callee = node.children[0].value
                if callee in intrinsics:
                    return True
                if (allocating is not None and callee in _DEFAULT_ALLOCATION_CALLS
                        and name not in ir.imported and 'indirect' not in attrs):
                    allocating.add(name)
                extend(expression_children(node))
            else:
                extend(node.children)
                if 'fields' in attrs: extend(attrs['fields'].values())
            if 'body' in attrs: extend(attrs['body'])
            if 'else' in attrs: extend(attrs['else'])
    # Only a complete traversal can rule out default allocation.
    if allocating is not None: ir._summary_default_allocation = allocating
    return False


# For incremental/program_join.py: whether the pass runs is a fact of the whole program, so a module
# that is lowered alone and joined later always runs it.
ALWAYS = [False]


def analyze_arena_provenance(ir, *, export_effects=True):
    provenance = None
    if ALWAYS[0] or needs_arena_provenance(ir):
        # Editor-only IR needs no up-front scope map. Materialize it
        # selectively without omitting any summary or enforcement pass.
        provenance = ArenaProvenance(ir) if export_effects else ArenaProvenance(ir, defer_index=True)
        provenance.export_effects = export_effects
        provenance.run()
    if ir.task_functions: TaskAllocators(ir, provenance).run()
    return provenance


def summaries_without_allocators(ir, names):
    """name -> Summary of these functions of a program that needs_arena_provenance() leaves out.

    No rule of the pass can be broken there, but a caller in another module may have an allocator. A function
    with a plain signature can still allocate through a local helper. Keep its complete
    call chain when the lowered module has default-domain allocation operations."""
    if not names: return {}
    allocating = getattr(ir, '_summary_default_allocation', None)
    if allocating is None:
        allocating = {name for name, imported in ir.imported.items() if imported.memory.allocates_from}
        allocating.update(name for name, fn in ir.functions.items() if name not in ir.imported and any(
            node.kind == 'call' and ir.call_parts(node)[0] in _DEFAULT_ALLOCATION_CALLS for node in walk(fn)))
    def plain(function):
        return function.attrs['return'].name in PLAIN_TYPES and all(
            p.attrs['type'].name in PLAIN_TYPES and not p.attrs['mutable'] for p in function.attrs['params'])
    if not allocating and all(plain(ir.functions[name]) for name in names): return dict.fromkeys(names, Summary())
    # Graph discovery reads signatures and call sites only. Index bindings once we
    # know which bodies will participate in the fixed point.
    analysis = ArenaProvenance(ir, defer_index=True)

    def carries(function):
        if allocating: return True
        types = [function.attrs['return'], *(p.attrs['type'] for p in function.attrs['params'])]
        return not plain(function) and (any(p.attrs['mutable'] or p.attrs.get('readonly') for p in function.attrs['params']) or any(
            ty.name == 'slice' or borrowed_type(ty) or analysis.shape(ty, function) for ty in types))
    graph, callers = {}, defaultdict(set)
    pending = [name for name in names if carries(ir.functions[name])]
    while pending:
        name = pending.pop()
        if name in graph: continue
        graph[name] = set() if name in ir.imported else {callee for callee in analysis.summary_callees(name) if carries(ir.functions[callee])}
        for callee in graph[name]: callers[callee].add(name)
        pending += graph[name]
    if allocating:
        # A scalar-only branch cannot affect memory unless it reaches an
        # allocation. Keep all other signatures and their transitive callers.
        needed = {name for name in graph if name in allocating or not plain(ir.functions[name])
                  or any(p.attrs.get('readonly') for p in ir.functions[name].attrs['params'])}
        pending = list(needed)
        while pending:
            for caller in callers.get(pending.pop(), ()):
                if caller not in needed:
                    needed.add(caller)
                    pending.append(caller)
        for name in graph.keys() - needed:
            del graph[name]
            for caller in callers.pop(name, ()):
                if caller in needed: graph[caller].remove(name)
    functions = {name: function for name, function in ir.functions.items() if name in graph}
    analysis.index_functions(functions.values())
    # The program does not run the pass, so its tree gets no mark of it: a kept module is joined as it is.
    analysis.export_effects = False
    analysis.converge(callers, graph, functions)
    return analysis.summaries


class TaskAllocators:
    """Refuses code that uses the arena of a task before the task is joined (E172).

    An Arena has no lock, and a value in it can allocate from it when it grows. So a task holds the
    arenas behind all its arguments, those it can allocate from alone. A parameter stands for every
    arena the program passes it.

    The system heap is thread-safe, but live_allocations() in a spawn the caller runs must see what
    the pending spawns allocate and release, and a native provider locks out every other allocation:
    such a spawn ends a batch of pooled spawns."""
    def __init__(self, ir, provenance):
        self.ir, self.info = ir, ir.binding_info
        self.calls = provenance.call_allocators if provenance else {}
        self.reads = provenance.call_reads if provenance else {}
        self.received = provenance.received if provenance else {}
        self.passed_at = provenance.passed_at if provenance else {}
        self.sources = provenance.sources if provenance else {}
        self.resolved = {}
        self.function = None

    def run(self):
        for name in sorted(self.ir.task_functions):
            # Without an allocator in this program nothing asks, but a caller in another module may have one.
            if not self.received and self.ir.functions[name].attrs['params']: self.ir.arena_parameters.add(name)
            self.function = name
            self.held(self.ir.functions[name].children, {}, set())
            self.block(self.ir.functions[name].children)

    def held(self, body, tasks, moved, inside=None):
        """tasks: spawn number -> (name of the handle, the arenas it allocates from, the others it reads).
        moved: the locals that are moved out on every path to here; none gets a value again.
        inside: the owners bound since the innermost loop around body began, or None outside a loop.

        Returns moved after the body, or None when its end is not reached. The end of a block releases
        its owners, beside the tasks of a scope around it. The brace of a task_scope and an exit from the
        function wait for the tasks first. An owner bound beside a task of its arena stays until the join
        instead of its last use (task_keeps)."""
        tasks, around, bound, handles = dict(tasks), set(tasks), {}, set()
        for node in body:
            stray, kept = None, self.stored(node) if tasks else ()
            for item in self.evaluated(node):
                if 'task_join' in item.attrs: tasks.pop(item.attrs['task_join'], None)
                used = self.allocates(item)
                name, number = item.attrs.get('task_spawn', (None, None))
                read = set()
                for source in self.reads.get(id(item), ()): read |= self.resolve(source)
                for root in item.attrs.get('task_holds', ()): read |= self.behind(root)
                for task, takes, reads in tasks.values():
                    shared = used & (takes | reads) | read & takes
                    if shared - {'provider'}: self.refuse(item, task, f"{f'task {name}' if name is not None else 'this'} uses it too", min(shared - {'provider'}))
                if name is not None: tasks[number] = name, used, read - used; handles.add(node.attrs.get('binding'))
                if item.kind == 'prefix' and item.value == 'move' and (binding := self.root(item)) is not None:
                    # A break or continue releases what the body holds, so there a new place does not keep an owner from outside.
                    stays = id(item) in kept and (inside is None or binding in inside)
                    if tasks and not stays and binding not in handles: stray = stray or self.releases(binding, tasks) and item
                    moved.add(binding)
            if stray is not None: self.refuse_release(stray, self.root(stray), tasks, 'this releases')
            if node.kind == 'assign' and node.attrs.get('replaces_owner') and (binding := self.root(node.children[0])) is not None:
                self.refuse_release(node, binding, tasks, 'this assignment releases the old value of')
            if tasks and node.kind == 'destructure' and any(owns(ty, self.ir.records) for _, _, _, dropped in node.children[0].attrs.get('layouts', ())
                                                            for _, ty, _ in dropped):
                found = self.releases(self.root(node.children[0].children[0]), tasks)
                if found: self.refuse(node, found[0], 'this arm releases what its patterns drop', found[1])
            for owner in [node, *node.attrs.get('bindings', ())] if node.kind in {'bind', 'destructure'} else ():
                if 'binding' in owner.attrs and not owner.attrs.get('borrow_alias') and owns(owner.attrs['resolved'], self.ir.records):
                    bound[owner.attrs['binding']] = owner
                    if inside is not None: inside.add(owner.attrs['binding'])
                    moved.discard(owner.attrs['binding'])
            # No owner from outside a loop is kept in it beside a task, so what break and continue release never lies in the arena of one.
            if node.kind in {'return', 'break', 'continue'}: return None
            if tasks:
                node.attrs['task_keeps'] = sorted(b for b in bound if b not in handles and self.releases(b, tasks))
            if node.kind == 'if':
                ends = [self.held(node.attrs[key], tasks, set(moved), inside) for key in ('body', 'else')]
                ends = [end for end in ends if end is not None]
                if not ends: return None
                moved = set.intersection(*ends)
            elif node.kind in {'for', 'while'}:
                self.held(node.attrs['body'], tasks, set(moved), set())
            elif node.kind in {'with', 'unsafe'}:
                moved = self.held(node.attrs['body'], tasks, moved, inside)
                if moved is None: return None
        tasks = {number: task for number, task in tasks.items() if number in around}
        for binding, node in bound.items():
            if binding not in moved: self.refuse_release(node, binding, tasks, 'the end of this block releases')
        return moved

    def releases(self, binding, tasks):
        """The (task, arena) that ending this owner would touch, or None. An arena lies in itself."""
        arenas = self.behind(binding) | {binding}
        return next(((task, min(shared)) for task, takes, reads in tasks.values()
                     if (shared := (arenas & (takes | reads)) - {'provider'})), None)

    def refuse_release(self, node, binding, tasks, what):
        found = self.releases(binding, tasks)
        if found: self.refuse(node, found[0], f"{what} {self.info[binding]['name']}" + (', which lies in it' if binding != found[1] else ''), found[1])

    @staticmethod
    def root(node):
        """The local a place starts at."""
        while node.kind in {'member', 'index', 'slice', 'enum_borrow', 'prefix', 'deref'}: node = node.children[0]
        return node.attrs.get('binding') if node.kind == 'name' else None

    @staticmethod
    def stored(node):
        """The moves of a binding or an assignment whose value stays alive in the new place."""
        pending, found = [node.children[-1]] if node.kind in {'bind', 'assign'} and node.children else [], set()
        while pending:
            item = pending.pop()
            if item.kind == 'prefix' and item.value == 'move': found.add(id(item))
            elif item.kind in {'record', 'array', 'variant'}: pending.extend(expression_children(item))
        return found

    def refuse(self, node, task, what, arena):
        info = self.info[arena]
        own = any(item.attrs.get('binding') == arena for item in walk(self.ir.functions[self.function]))
        raise Fault('E172', f"Arena {info['name']} belongs to task {task} until it is joined, and {what}"
                    + ('' if own else f". {self.passed(arena)}"), node.token,
                    f"Give each task an arena of its own, or join the task first with task.join(move {task}).")

    def passed(self, arena):
        """Where the calls of this function bring in an arena of another one. The check takes all calls together."""
        function, parts = self.ir.functions[self.function], []
        for index, parameter in enumerate(function.attrs['params']):
            calls = [self.passed_at[source[0]][self.function, index, source].token
                     for source in self.received.get((self.function, index), ()) if arena in self.resolve(source)]
            lines = sorted({(token.file, token.line) for token in calls})
            if lines: parts.append(f"as {parameter.value} on line " + ", ".join(
                str(line) if file == function.token.file else f"{line} of {file.rsplit('/', 1)[-1]}" for file, line in lines))
        return (f"The calls of {self.function.rsplit('__', 1)[-1]}() pass it {' and '.join(parts)}, "
                "and a function is checked once for all its calls")

    @staticmethod
    def evaluated(node):
        """The expressions of a statement, without its blocks, each after its operands."""
        pending, found = list(expression_children(node)), []
        while pending:
            item = pending.pop()
            found.append(item)
            pending.extend(expression_children(item))
        return reversed(found)

    def allocates(self, item):
        found = set()
        for source in self.calls.get(id(item), ()): found |= self.resolve(source)
        if item.kind == 'call' and 'indirect' not in item.attrs and item.children[0].value not in self.ir.functions:
            # A builtin changes its first operand, as buffer.push(mut items, x) does.
            for index, operand in enumerate(self.ir.call_parts(item)[1]):
                if index and not (operand.kind == 'prefix' and operand.value == 'mut'): continue
                if self.changes(item) and self.root(operand) is not None: found |= self.behind(self.root(operand))
        return found

    @staticmethod
    def changes(call):
        return call.children[0].value in _CHANGING_INTRINSICS

    def behind(self, binding):
        """The arenas that may hold the value of a local or a parameter."""
        return set().union(*(self.resolve(source) for source in self.sources.get(binding, ())))

    def block(self, body):
        from crank_lang.frontend.task_forms import end_batch
        pending = None
        for node in body:
            if pending is not None or 'task_parallel' in node.attrs:
                pending = end_batch(node, pending or [], self.uses, self.conflict)
            for key in ('body', 'else'): self.block(node.attrs.get(key, ()))

    @staticmethod
    def conflict(first, second):
        # A provider call locks out every other allocation in the process, the heap's included.
        return 'provider' in first[0] | second[0] or first[1] or second[1]

    def uses(self, node):
        allocators, counts = set(), False
        for item in walk(node):
            for source in self.calls.get(id(item), ()): allocators |= self.resolve(source)
            counts = counts or item.kind == 'call' and self.reads_count(item)
        return allocators, counts

    def resolve(self, source):
        """The local Arenas behind an atom of a function, through every call that fills its parameters."""
        if source not in self.resolved:
            found, seen, pending = set(), {source}, [source]
            while pending:
                name, atom = pending.pop()
                if atom.kind == 'local':
                    found.add('provider' if self.info[atom.index].get('arena_kind') == 'native' else atom.index)
                elif atom.kind != 'system':
                    self.ir.arena_parameters.add(name)
                    sources = self.received.get((name, atom.index), set()) - seen
                    seen |= sources; pending.extend(sources)
            self.resolved[source] = found
        return self.resolved[source]

    def reads_count(self, call):
        pending, seen = [call], set()
        while pending:
            for item in walk(pending.pop()):
                name = item.children[0].value if item.kind == 'call' else None
                if name == 'live_allocations': return True
                if name in self.ir.functions and name not in seen:
                    seen.add(name); pending.extend(self.ir.functions[name].children)
        return False


class ArenaCleanupVerifier:
    """Replay named owners and pending expression owners at actual boundaries."""
    def __init__(self, ir):
        self.ir, self.info = ir, ir.binding_info
        self.owns = owner_predicate(ir.records)
        self.temporary_roots = {}
        self.types = ClosureTypes(ir.records)
        self.function = self.statement = None  # being replayed

    def invalidate(self, identity, active, node):
        for owner in active - {identity}:
            roots = self.temporary_roots[owner] if owner < 0 else self.info[owner].get('arena_roots', ())
            if identity in roots:
                fail(node, 'Arena invalidation precedes cleanup of dependent storage')

    def stale(self, identity, arena, node):
        """E230 at the reset, with the read that comes after it as the note."""
        name, space = self.info[identity]['name'], self.info[arena]['name']
        attrs = self.statement.attrs
        read = {n for n in {*attrs['live_after'], *attrs['deferred_live']} if identity in effective_live(self.ir, [n])}
        if not read:
            raise Fault('E230', f"Closure {name} is destroyed after its arena {space} was reset", node.token,
                        f"End the block that holds {name} before the reset.")
        reads = [(n.token.line, n.token.col) for n in walk(self.function) if n.kind == 'name' and n.attrs.get('binding') in read]
        here = (node.token.line, node.token.col)
        later = [at for at in reads if at > here] or reads  # else a loop comes back to it
        raise Fault('E230', f"Closure {name} is used after its arena {space} was reset", node.token,
                    f"{name} is used after the reset on line {min(later)[0]}." if later else '')

    def reset(self, arena, active, node):
        """E230 for a closure that outlives this reset of its arena. An environment
        pointer owns nothing, so liveness decides for it; pending cleanup does for owners."""
        if not self.types.any: return
        attrs = self.statement.attrs
        for identity in sorted({*attrs['live_after'], *attrs['deferred_live']} - {arena}):
            if any(root >= 0 and arena in self.info[root].get('arena_roots', ()) and self.types.pointer(self.info[root]['type'])
                   for root in effective_live(self.ir, [identity])):
                self.stale(identity, arena, node)
        for owner in sorted(owner for owner in active if owner >= 0):
            if arena in self.info[owner].get('arena_roots', ()) and self.types.closure(self.info[owner]['type']):
                self.stale(owner, arena, node)

    def release(self, identity, active, node):
        if identity >= 0 and identity in active and self.info[identity]['type'].name in {'Arena', 'NativeAllocator'}:
            self.invalidate(identity, active, node)
        active.discard(identity)

    def cleanup(self, identities, active, node):
        # Expression owners register after enclosing scope owners. Conservative
        # duplicate transfer obligations may be discharged with their temporary
        # batch; no guest invalidation occurs inside those destruction actions.
        for identity in sorted(identities, key=lambda x: (x < 0, x), reverse=True):
            self.release(identity, active, node)

    def expression(self, node, active):
        for child in expression_children(node): self.expression(child, active)
        if node.kind == 'prefix' and node.value == 'try':
            self.cleanup(active.copy(), active.copy(), node)
        if node.kind == 'call' and node.attrs.get('replaced_arena_roots'):
            self.replace(node, active)
        if node.kind == 'call' and node.children[0].value == 'arena_reset':
            arena = node.children[1].children[0].attrs['binding']
            self.reset(arena, active, node)
            self.invalidate(arena, active, node)
        roots = node.attrs.get('arena_value_roots')
        if roots:
            identity = -id(node)
            self.temporary_roots[identity] = roots
            active.add(identity)

    def replace(self, node, active):
        # Replacing an owning field destroys the old owner here; every local
        # Arena its storage may come from must still be live.
        for root in node.attrs.get('replaced_arena_roots', ()):
            info = self.info[root]
            if info['kind'] == 'local' and info['type'].name in {'Arena', 'NativeAllocator'} and root not in active:
                fail(node, 'Owning field replacement destroys storage of an invalidated Arena')

    def finish_statement(self, active, inherited, node):
        self.cleanup({owner for owner in active - inherited if owner < 0}, active, node)

    def block(self, body, active, parameters=(), loops=()):
        """loops: (label, owners active before the loop) of each enclosing loop, innermost last."""
        local = set(parameters)
        for node in body:
            inherited = active.copy()
            if node.kind == 'drop':
                self.release(node.attrs['binding'], active, node)
                continue
            self.statement = node
            for child in node.children: self.expression(child, active)
            if node.kind == 'assign' and node.attrs.get('replaces_owner'):
                self.replace(node, active)
            if node.kind == 'bind' and not node.attrs.get('borrow_alias') and self.owns(node.attrs['resolved']):
                identity = node.attrs['binding']
                for root in self.info[identity].get('arena_roots', ()):
                    if root != identity and root >= identity:
                        fail(node, 'Arena dependencies must precede their owners in cleanup registration order')
                active.add(identity); local.add(identity)
            elif node.kind == 'destructure':
                for binding in node.attrs['bindings']:
                    if self.owns(binding.attrs['resolved']):
                        identity = binding.attrs['binding']; active.add(identity); local.add(identity)
            if node.kind == 'return':
                self.cleanup(active.copy(), active.copy(), node)
                return False
            if node.kind in {'break', 'continue'}:
                self.cleanup(active - loop_target(loops, node, set()), active, node)
                return False
            if node.kind == 'if':
                yes, no = active.copy(), active.copy()
                yes_falls = self.block(node.attrs['body'], yes, loops=loops)
                no_falls = self.block(node.attrs['else'], no, loops=loops)
                active.clear()
                if yes_falls: active.update(yes)
                if no_falls: active.update(no)
                if not (yes_falls or no_falls): return False
            elif node.kind in {'for', 'while'}:
                if node.kind == 'while':
                    # loop_condition destroys only its newly pending owners
                    # before entering the body; enclosing if/for temps stay live.
                    self.finish_statement(active, inherited, node)
                after = active.copy()
                self.block(node.attrs['body'], after, loops=(*loops, (node.attrs.get('label'), active.copy())))
                active.update(after)
            elif node.kind in {'with', 'unsafe'}:
                if not self.block(node.attrs['body'], active, loops=loops): return False
            self.finish_statement(active, inherited, node)
        if body: self.cleanup(local, active, body[-1])
        return True

    def run(self, selected=None):
        for fn in self.ir.functions.values():
            if selected is not None and fn.value not in selected: continue
            self.function = fn
            params = {p.attrs['binding'] for p in fn.attrs['params'] if not p.attrs['mutable'] and not p.attrs.get('readonly') and self.owns(p.attrs['type'])}
            self.block(fn.children, params.copy(), params)


def verify_arena_cleanup(ir, *, opening=None):
    """Replay concrete cleanup edges in definition order after inserting drops.

    Only an immediately preceding editor analysis can restrict this replay.
    Each rejection needs a named root, a temporary or replacement root, a
    reset, or a region backing in the same function. Drop insertion creates
    no such facts. Independent verification always visits the entire IR.
    """
    if any('arena_roots' in info for info in ir.binding_info.values()):
        ArenaCleanupVerifier(ir).run(None if opening is None else opening.cleanup_functions)
    if any('arena_backing_binding' in info for info in ir.binding_info.values()):
        RegionLoanVerifier(ir).run(None if opening is None else opening.region_functions)


class RegionLoanVerifier:
    """Replay exclusive backing loans through actual drops and deferred cleanup.

    Arena allocation is the only access allowed through its byte region while
    borrowed. Ordinary view origins stop at typed Buffer storage; owner-to-Arena
    edges are deliberately not raw-byte aliases.
    """
    def __init__(self, ir):
        self.ir, self.info = ir, ir.binding_info
        self.regions = {identity: info['arena_backing_binding']
                        for identity, info in self.info.items() if 'arena_backing_binding' in info}

    def raw_origins(self, identity):
        roots, pending = set(), [identity]
        while pending:
            current = pending.pop()
            if current in roots or current < 0: continue
            roots.add(current)
            if self.info[current]['type'] != _ARENA_TYPE:
                pending.extend(self.info[current].get('origins', ()))
        return roots

    def expression(self, node, active, frames):
        if node.kind == 'name' and 'binding' in node.attrs:
            identity = node.attrs['binding']
            if self.info[identity]['type'] != _ARENA_TYPE:
                if self.raw_origins(identity) & set(active.values()):
                    fail(node, 'Raw backing access overlaps a live fixed-region Arena')
        for child in expression_children(node): self.expression(child, active, frames)
        if node.kind == 'prefix' and node.value == 'try':
            # Keep success state intact. The independent error edge executes
            # pending defers before owning cleanup, even before a later drop.
            self.cleanup(active, frames)

    def cleanup(self, active, frames, start=0):
        state = dict(active)
        scopes = [{'owners': list(frame['owners']), 'defers': list(frame['defers'])}
                  for frame in frames]
        for index in range(len(scopes)-1, start-1, -1):
            frame = scopes[index]
            while frame['defers']:
                deferred = frame['defers'].pop()
                # Remove the currently executing defer before checking a nested
                # try edge; a failed defer cannot run itself recursively.
                self.expression(deferred.children[0], state, scopes[:index+1])
            for identity in reversed(frame['owners']): state.pop(identity, None)
        return state

    def block(self, body, active, frames, loops=()):
        """loops: (label, frame count before the body) of each enclosing loop, innermost last."""
        frame = {'owners': [], 'defers': []}
        frames.append(frame)
        try:
            for node in body:
                if node.kind == 'drop':
                    active.pop(node.attrs['binding'], None)
                    continue
                if node.kind == 'defer':
                    frame['defers'].append(node)
                    continue
                for child in node.children: self.expression(child, active, frames)
                if node.kind == 'bind' and node.attrs['binding'] in self.regions:
                    identity = node.attrs['binding']
                    backing = self.regions[identity]
                    if backing in active.values(): fail(node, 'Fixed-region backing already has a live Arena')
                    active[identity] = backing
                    frame['owners'].append(identity)
                if node.kind == 'return':
                    self.cleanup(active, frames)
                    return False
                if node.kind in {'break', 'continue'}:
                    self.cleanup(active, frames, loop_target(loops, node, 0))
                    return False
                if node.kind == 'if':
                    yes, no = dict(active), dict(active)
                    yes_falls = self.block(node.attrs['body'], yes, frames, loops)
                    no_falls = self.block(node.attrs['else'], no, frames, loops)
                    active.clear()
                    if yes_falls: active.update(yes)
                    if no_falls: active.update(no)
                    if not (yes_falls or no_falls): return False
                elif node.kind in {'for', 'while'}:
                    after = dict(active)
                    self.block(node.attrs['body'], after, frames, (*loops, (node.attrs.get('label'), len(frames))))
                    active.update(after)
                elif node.kind in {'with', 'unsafe'}:
                    if not self.block(node.attrs['body'], active, frames, loops): return False
            state = self.cleanup(active, frames, len(frames)-1)
            active.clear(); active.update(state)
            return True
        finally:
            frames.pop()

    def run(self, selected=None):
        for function in self.ir.functions.values():
            if selected is None or function.value in selected: self.block(function.children, {}, [])
