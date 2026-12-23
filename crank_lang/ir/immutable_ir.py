"""Opt-in immutable representation of one already checked/lowered function.

This is a freeze/thaw compatibility adapter, not a semantic cache or a proof of
ownership. Callers must run the normal checking, specialization, lifetime,
provenance, drop insertion and IR verification pipeline before capture. The
additional structural verification here cannot replace those passes.

The function's reachable graph, its binding_info closure, and selected
per-function checked summaries are captured. Other ProgramIR globals
(analysis_stats, source_inputs, declarations and export tables) are not included
or authenticated. Numeric binding IDs and any opt-in structural function/local
metadata are retained as values; neither grants reuse authority. There is deliberately no installation,
revision-selection, interning, hashing, cross-edit reuse or binding-remapping
API. Thawed functions can be reattached only with compatible checked program
context; a trusted producer must establish any reuse authority.

All graph records are slot-frozen and contain only immutable values/handles.
Handles belong to their snapshot. Mutable aliases, including record state-dict
aliases, survive thaw; each thaw allocates its own mutable graph. Cycles and
unknown Python representations fail explicitly. Public APIs accept no serialized data.
"""
from dataclasses import dataclass
import marshal
import zlib

from crank_lang.semantics.affine import Affine
from crank_lang.frontend.frontend import Node, Token, Ty
from crank_lang.ir.ir import ProgramIR
from crank_lang.ir.ir_verify import verify_ir


class SnapshotError(ValueError):
    """The graph cannot be represented by this bounded compatibility adapter."""


@dataclass(frozen=True, slots=True)
class Handle:
    index: int

    def __post_init__(self):
        if type(self.index) is not int or self.index < 0:
            raise SnapshotError('A graph handle requires a nonnegative integer')


_ATOMS = (type(None), bool, int, float, str, bytes)
_ATOM_TYPES = frozenset(_ATOMS)


def _value(value):
    value_type = type(value)
    if value_type not in _ATOM_TYPES and value_type is not Handle:
        raise TypeError('Immutable graph edges require an atom or Handle')


def _items(items):
    if type(items) is not tuple:
        raise TypeError('Immutable sequence payloads require a tuple')
    for value in items:
        _value(value)


@dataclass(frozen=True, slots=True)
class _Record:
    fields: Handle

    def __post_init__(self):
        if type(self.fields) is not Handle:
            raise TypeError('Record fields require an ordered-mapping Handle')


@dataclass(frozen=True, slots=True)
class FrozenNode(_Record):
    pass


@dataclass(frozen=True, slots=True)
class FrozenToken(_Record):
    pass


@dataclass(frozen=True, slots=True)
class FrozenType(_Record):
    pass


@dataclass(frozen=True, slots=True)
class FrozenAffine(_Record):
    pass


@dataclass(frozen=True, slots=True)
class FrozenOrderedMapping:
    items: tuple

    def __post_init__(self):
        if type(self.items) is not tuple:
            raise TypeError('Immutable mappings require a tuple of pairs')
        for pair in self.items:
            if type(pair) is not tuple or len(pair) != 2:
                raise TypeError('Immutable mapping entries require tuple pairs')
            _value(pair[0]); _value(pair[1])


@dataclass(frozen=True, slots=True)
class FrozenSequence:
    kind: str
    items: tuple

    def __post_init__(self):
        if type(self.kind) is not str or self.kind not in ('list', 'tuple'):
            raise SnapshotError('Unsupported immutable sequence kind')
        _items(self.items)


@dataclass(frozen=True, slots=True)
class FrozenSet:
    kind: str
    items: frozenset

    def __post_init__(self):
        if type(self.kind) is not str or self.kind not in ('set', 'frozenset'):
            raise SnapshotError('Unsupported immutable set kind')
        if type(self.items) is not frozenset:
            raise TypeError('Immutable set payloads require a frozenset')
        for value in self.items:
            _value(value)


_RECORD_CLASSES = {Node: FrozenNode, Token: FrozenToken, Ty: FrozenType, Affine: FrozenAffine}
_MUTABLE_CLASSES = {value: key for key, value in _RECORD_CLASSES.items()}
_CAPTURE_TYPES = frozenset((*_RECORD_CLASSES, dict, list, tuple, set, frozenset))
_GRAPH_CLASSES = tuple(_MUTABLE_CLASSES) + (FrozenOrderedMapping, FrozenSequence, FrozenSet)


def _validate_edge(edge, graph_size):
    _value(edge)
    if type(edge) is Handle and edge.index >= graph_size:
        raise SnapshotError('Graph handle is outside its snapshot')


@dataclass(frozen=True, slots=True, eq=False)
class FunctionSnapshot:
    name: str
    root: Handle
    binding_info: Handle
    summary_context: Handle
    graph: tuple

    def __post_init__(self):
        if type(self.name) is not str or type(self.graph) is not tuple:
            raise TypeError('Function snapshots require a name and immutable graph tuple')
        if type(self.root) is not Handle:
            raise TypeError('Function snapshots require a root Handle')
        if type(self.binding_info) is not Handle or type(self.summary_context) is not Handle:
            raise TypeError('Function snapshots require binding and summary Handles')
        for record in self.graph:
            if type(record) not in _GRAPH_CLASSES:
                raise TypeError('Unsupported immutable graph record')
            # Validate each payload edge and its handle bound in one pass.
            # Builder-created records defer per-record constructor validation
            # here; caller-created records receive the same full validation.
            if type(record) in _MUTABLE_CLASSES:
                if type(record.fields) is not Handle:
                    raise TypeError('Record fields require an ordered-mapping Handle')
                _validate_edge(record.fields, len(self.graph))
            elif type(record) is FrozenOrderedMapping:
                if type(record.items) is not tuple:
                    raise TypeError('Immutable mappings require a tuple of pairs')
                for pair in record.items:
                    if type(pair) is not tuple or len(pair) != 2:
                        raise TypeError('Immutable mapping entries require tuple pairs')
                    for edge in pair:
                        _validate_edge(edge, len(self.graph))
            elif type(record) is FrozenSequence:
                if type(record.kind) is not str or record.kind not in ('list', 'tuple'):
                    raise SnapshotError('Unsupported immutable sequence kind')
                if type(record.items) is not tuple:
                    raise TypeError('Immutable sequence payloads require a tuple')
                for edge in record.items:
                    _validate_edge(edge, len(self.graph))
            else:
                if type(record.kind) is not str or record.kind not in ('set', 'frozenset'):
                    raise SnapshotError('Unsupported immutable set kind')
                if type(record.items) is not frozenset:
                    raise TypeError('Immutable set payloads require a frozenset')
                for edge in record.items:
                    _validate_edge(edge, len(self.graph))
            if type(record) in _MUTABLE_CLASSES and type(self.resolve(record.fields)) is not FrozenOrderedMapping:
                raise SnapshotError('Record state must be an ordered mapping')
        if type(self.resolve(self.root)) is not FrozenNode:
            raise SnapshotError('Function snapshot root must be a node')
        if type(self.resolve(self.binding_info)) is not FrozenOrderedMapping:
            raise SnapshotError('Function binding metadata must be an ordered mapping')
        if type(self.resolve(self.summary_context)) is not FrozenOrderedMapping:
            raise SnapshotError('Function summary context must be an ordered mapping')

    def resolve(self, handle):
        """Inspect an immutable record in O(1); this grants no reuse authority."""
        if type(handle) is not Handle or handle.index >= len(self.graph):
            raise SnapshotError('Graph handle is outside its snapshot')
        return self.graph[handle.index]


class _Builder:
    _handle = Handle

    def __init__(self):
        self.graph, self.seen, self.active = [], {}, set()

    def encode(self, value):
        kind = type(value)
        if kind in _ATOM_TYPES:
            return value
        if kind not in _CAPTURE_TYPES:
            raise TypeError('Unsupported function snapshot value: ' + kind.__name__)
        identity = id(value)
        if identity in self.active:
            raise SnapshotError('Cyclic function snapshot graph')
        if identity in self.seen:
            return self.seen[identity]
        index = len(self.graph)
        handle = self._handle(index)
        self.seen[identity] = handle
        self.graph.append(None)
        self.active.add(identity)
        if kind in _RECORD_CLASSES:
            # Capture the state dict as its own object, preserving aliases to it.
            record = self._record(_RECORD_CLASSES[kind], self.encode(vars(value)))
        elif kind is dict:
            record = self._record(FrozenOrderedMapping, tuple((self.encode(k), self.encode(v)) for k, v in value.items()))
        elif kind in (list, tuple):
            record = self._record(FrozenSequence, kind.__name__, tuple(self.encode(v) for v in value))
        else:
            record = self._record(FrozenSet, kind.__name__, frozenset(self.encode(v) for v in value))
        self.graph[index] = record
        self.active.remove(identity)
        return handle

    @staticmethod
    def _record(record_type, first, second=None):
        """Build trusted records; FunctionSnapshot validates the complete graph."""
        record = object.__new__(record_type)
        if record_type in _MUTABLE_CLASSES:
            object.__setattr__(record, 'fields', first)
        elif record_type is FrozenOrderedMapping:
            object.__setattr__(record, 'items', first)
        else:
            object.__setattr__(record, 'kind', first)
            object.__setattr__(record, 'items', second)
        return record


def _function_nodes(function):
    """Walk a function's own nodes and container metadata without global IR edges."""
    pending = [function]
    seen = set()
    while pending:
        value = pending.pop()
        kind = type(value)
        if kind is Node:
            if id(value) in seen:
                continue
            seen.add(id(value))
            yield value
            pending.extend(value.children)
            pending.extend(value.attrs.values())
        elif kind is dict:
            if id(value) in seen:
                continue
            seen.add(id(value))
            for key, item in value.items():
                pending.append(key); pending.append(item)
        elif kind in (list, tuple, set, frozenset):
            if id(value) in seen:
                continue
            seen.add(id(value))
            pending.extend(value)


def _declared_bindings(function):
    # Bindings assigns IDs in declaration order. The IR's IDs are already that
    # order, even when nested branches are visited through attrs containers.
    return {node.attrs['binding'] for node in _function_nodes(function)
            if type(node.attrs.get('binding')) is int and node.kind in {'param', 'bind', 'for', 'destructure_field'}}


def _binding_closure(ir, declared):
    selected = set(declared)
    pending = list(declared)
    while pending:
        identity = pending.pop()
        if identity not in ir.binding_info:
            raise SnapshotError('Function references missing binding metadata')
        info = ir.binding_info[identity]
        roots = []
        for key in ('origins', 'arena_roots'):
            roots.extend(info.get(key, ()))
        roots.append(info.get('arena_backing_binding'))
        for root in roots:
            if type(root) is int and root >= 0 and root not in selected:
                selected.add(root)
                pending.append(root)
    return selected


_SUMMARY_FIELDS = ('return_origins', 'owner_effects', 'allocator_effects',
                   'arena_return_params', 'native_callback_effects')


def _function_capture_inputs(ir, name):
    function = ir.functions[name]
    if type(function) is not Node or function.kind != 'fn' or function.value != name:
        raise SnapshotError('Function name does not identify a lowered function')
    ids = _binding_closure(ir, _declared_bindings(function))
    bindings = {identity: ir.binding_info[identity] for identity in sorted(ids)}
    summaries = {key: function.attrs[key] for key in _SUMMARY_FIELDS if key in function.attrs}
    return function, bindings, summaries


def _freeze_function_verified(ir, name):
    function, bindings, summaries = _function_capture_inputs(ir, name)
    builder = _Builder()
    try:
        root = builder.encode(function)
        binding_info = builder.encode(bindings)
        summary_context = builder.encode(summaries)
        return FunctionSnapshot(name, root, binding_info, summary_context, tuple(builder.graph))
    except RecursionError as error:
        raise SnapshotError('Function snapshot exceeds the traversal depth limit') from error


# Compact images stay inside one producer. All graph edges are atoms or singleton
# index tuples. The codec never serializes Python classes or application objects.
_GRAPH_TAGS = {kind: index for index, kind in enumerate(_GRAPH_CLASSES)}

# A retained image is the record table deflated at the fastest level. Record
# tables repeat key references, handles and small integers, so they shrink to
# roughly a fifth while every replay still decodes the exact same records. The
# output depends only on the record bytes, so equal graphs keep equal images
# within a producer, and the stream checksum rejects a damaged image before any
# record is decoded.
_IMAGE_LEVEL = 1


def _pack_image(roots, graph):
    return zlib.compress(marshal.dumps((roots, graph)), _IMAGE_LEVEL)


def _image_payload(image):
    """Return the record-table bytes of a producer-local image, or fail closed."""
    if type(image) is not bytes:
        raise TypeError('Lowered-body images are producer-local bytes')
    try:
        return zlib.decompress(image)
    except zlib.error as error:
        raise SnapshotError('Lowered-body image is damaged') from error


class _ImageBuilder(_Builder):
    @classmethod
    def capture(cls, *values):
        # The inherited encode defines the format; _encode_image is its
        # specialized equivalent for this hot producer-local path.
        try:
            # CPython marshal uses reference counts to decide which handles to
            # tag as shared. Keep the handle table alive through packing, just
            # like _Builder.seen, independent of cyclic collection timing.
            handles = {}
            return _pack_image(*_encode_image(values, handles))
        except RecursionError as error:
            raise SnapshotError('Function snapshot exceeds the traversal depth limit') from error

    @staticmethod
    def _handle(index):
        return (index,)

    @staticmethod
    def _record(record_type, *fields):
        return (_GRAPH_TAGS[record_type], *fields)


def _encode_image(values, seen=None):
    """Encode records exactly as _ImageBuilder.encode would, in one closure.

    Records and indexes follow the same preorder. A slot that is still None
    belongs to an object on the active path, so revisiting it is a cycle.
    """
    graph = []
    if seen is None:
        seen = {}
    atoms = _ATOM_TYPES
    supported = _CAPTURE_TYPES
    record_tags = {kind: _GRAPH_TAGS[frozen] for kind, frozen in _RECORD_CLASSES.items()}
    mapping_tag = _GRAPH_TAGS[FrozenOrderedMapping]
    sequence_tag = _GRAPH_TAGS[FrozenSequence]
    set_tag = _GRAPH_TAGS[FrozenSet]

    def encode(value):
        kind = type(value)
        if kind in atoms:
            return value
        if kind not in supported:
            raise TypeError('Unsupported function snapshot value: ' + kind.__name__)
        identity = id(value)
        handle = seen.get(identity)
        if handle is not None:
            if graph[handle[0]] is None:
                raise SnapshotError('Cyclic function snapshot graph')
            return handle
        index = len(graph)
        handle = (index,)
        seen[identity] = handle
        graph.append(None)
        tag = record_tags.get(kind)
        if tag is not None:
            record = (tag, encode(vars(value)))
        elif kind is dict:
            record = (mapping_tag, tuple([
                (key if type(key) in atoms else encode(key),
                 item if type(item) in atoms else encode(item))
                for key, item in value.items()]))
        elif kind is list or kind is tuple:
            record = (sequence_tag, kind.__name__, tuple([
                item if type(item) in atoms else encode(item) for item in value]))
        else:
            record = (set_tag, kind.__name__, frozenset([encode(item) for item in value]))
        graph[index] = record
        return handle

    try:
        return tuple([encode(value) for value in values]), graph
    finally:
        # Break the recursive closure so the table can be released promptly.
        del encode


def _thaw_lowered_body(image, *, _validate_node=None):
    # The encoder rejects cycles and emits only exact supported types. Each call
    # reconstructs an independent mutable graph, including aliased state dicts.
    (root,), records = marshal.loads(_image_payload(image))
    memo = {}
    valid = True
    mutable_classes, mapping_tags, containers = _THAW_MUTABLE, _THAW_MAPPING, _CONTAINERS
    new, set_state, lookup = object.__new__, object.__setattr__, memo.get

    def decode(edge):
        # Only handles reach this function: atoms are stored inline in their
        # record and copied by the caller, which is most edges of a body.
        # A decoded record is never None, so one lookup answers the memo.
        nonlocal valid
        index = edge[0]
        value = lookup(index)
        if value is not None:
            return value
        record = records[index]
        tag = record[0]
        mutable = mutable_classes[tag]
        if mutable is not None:
            value = new(mutable)
            fields = record[1]
            set_state(value, '__dict__', decode(fields) if type(fields) is tuple else fields)
            if _validate_node is not None and valid and mutable is Node:
                valid = _validate_node(value)
        elif mapping_tags[tag]:
            value = {(decode(k) if type(k) is tuple else k): (decode(v) if type(v) is tuple else v)
                     for k, v in record[1]}
        else:
            collection = containers[record[1]]
            value = [decode(item) if type(item) is tuple else item for item in record[2]]
            if collection is not list:
                value = collection(value)
        memo[index] = value
        return value

    try:
        body = decode(root) if type(root) is tuple else root
        return body if valid else None
    except RecursionError as error:
        raise SnapshotError('Function snapshot exceeds the traversal depth limit') from error
    finally:
        # Release the decoded record table and memo at the end of replay, even
        # when Python has not yet collected the recursive decoder closure.
        records.clear()
        memo.clear()


_CONTAINERS = {kind.__name__: kind for kind in (list, tuple, set, frozenset)}
# Indexed by record tag, exactly as _GRAPH_CLASSES is.
_THAW_MUTABLE = tuple(_MUTABLE_CLASSES.get(kind) for kind in _GRAPH_CLASSES)
_THAW_MAPPING = tuple(kind is FrozenOrderedMapping for kind in _GRAPH_CLASSES)


class _CheckedGeneration:
    """Isolated snapshot data for one dependency-validated checked generation."""
    __slots__ = ('name', '_image', '_snapshot', '__weakref__')

    def __init__(self, ir, name):
        self.name = name
        self._image = _ImageBuilder.capture(*_function_capture_inputs(ir, name))
        self._snapshot = None

    def snapshot(self):
        if self._snapshot is None:
            roots, records = marshal.loads(_image_payload(self._image))
            handles = tuple(Handle(i) for i in range(len(records)))

            def edge(value):
                return handles[value[0]] if type(value) is tuple else value

            graph = []
            for tag, *fields in records:
                kind = _GRAPH_CLASSES[tag]
                if kind in _MUTABLE_CLASSES:
                    record = _Builder._record(kind, edge(fields[0]))
                elif kind is FrozenOrderedMapping:
                    items = tuple((edge(k), edge(v)) for k, v in fields[0])
                    record = _Builder._record(kind, items)
                else:
                    container, items = fields
                    record = _Builder._record(kind, container, type(items)(edge(v) for v in items))
                graph.append(record)
            self._snapshot = FunctionSnapshot(self.name, *(edge(v) for v in roots), tuple(graph))
            self._image = None
        return self._snapshot


def freeze_functions(ir, names=None):
    """Batch-capture checked functions with one whole-IR verification.

    Binding metadata and checked per-function summaries are descriptive snapshot
    contents only. They neither authorize reuse nor supply global dependencies.
    """
    if type(ir) is not ProgramIR:
        raise TypeError('freeze_functions requires a lowered ProgramIR')
    if names is None:
        selected = tuple(ir.functions)
    else:
        if type(names) not in (tuple, list):
            raise TypeError('Function names must be a tuple or list')
        selected = tuple(names)
    if any(type(name) is not str for name in selected):
        raise TypeError('Function names must be strings')
    if len(set(selected)) != len(selected):
        raise SnapshotError('Function batch contains duplicate names')
    verify_ir(ir)
    return _freeze_functions_verified(ir, selected)


def _freeze_functions_verified(ir, names):
    """Capture at the private boundary immediately after producer IR verification.

    This is not a public trust switch. Its sole caller is the incremental
    producer, after `Lowerer.lower()` has completed `verify_ir` successfully.
    """
    if type(ir) is not ProgramIR:
        raise TypeError('verified function capture requires a lowered ProgramIR')
    return tuple(_freeze_function_verified(ir, name) for name in names)


def freeze_function(ir, name):
    """Compatibility wrapper around the one-function batch path."""
    if type(name) is not str:
        raise TypeError('freeze_function requires a function name')
    return freeze_functions(ir, (name,))[0]


def thaw_function(snapshot):
    """Rebuild one detached mutable function; do not install or remap bindings."""
    if type(snapshot) is not FunctionSnapshot:
        raise TypeError('thaw_function requires a FunctionSnapshot')
    function, _, _ = _thaw_payload(snapshot, include_context=False)
    if function.kind != 'fn' or function.value != snapshot.name:
        raise SnapshotError('Snapshot does not contain its named function')
    return function


def thaw_function_with_context(snapshot):
    """Thaw a function and its binding/summary context as detached mutable data.

    The returned tuple is `(function, binding_info, summary_context)`. It grants
    no installation or reuse authority; a trusted producer must supply current
    global dependencies and validate any cache decision.
    """
    if type(snapshot) is not FunctionSnapshot:
        raise TypeError('thaw_function_with_context requires a FunctionSnapshot')
    function, binding_info, summary_context = _thaw_payload(snapshot, include_context=True)
    if function.kind != 'fn' or function.value != snapshot.name:
        raise SnapshotError('Snapshot does not contain its named function')
    return function, binding_info, summary_context


def _thaw_payload(snapshot, *, include_context):
    memo, active = {}, set()

    def decode(value):
        if type(value) in _ATOM_TYPES:
            return value
        record = snapshot.resolve(value)
        index = value.index
        if index in active:
            raise SnapshotError('Cyclic immutable snapshot graph')
        if index in memo:
            return memo[index]
        active.add(index)
        kind = type(record)
        if kind in _MUTABLE_CLASSES:
            result = object.__new__(_MUTABLE_CLASSES[kind])
            memo[index] = result
            object.__setattr__(result, '__dict__', decode(record.fields))
        elif kind is FrozenOrderedMapping:
            result = {}
            memo[index] = result
            for key, item in record.items:
                result[decode(key)] = decode(item)
        elif kind is FrozenSequence:
            if record.kind == 'list':
                result = []
                memo[index] = result
                result.extend(decode(item) for item in record.items)
            else:
                result = tuple(decode(item) for item in record.items)
                memo[index] = result
        else:
            items = (decode(item) for item in record.items)
            result = set(items) if record.kind == 'set' else frozenset(items)
            memo[index] = result
        active.remove(index)
        return result

    try:
        function = decode(snapshot.root)
        if include_context:
            binding_info = decode(snapshot.binding_info)
            summary_context = decode(snapshot.summary_context)
        else:
            binding_info = summary_context = None
    except RecursionError as error:
        raise SnapshotError('Function snapshot exceeds the traversal depth limit') from error
    return function, binding_info, summary_context
