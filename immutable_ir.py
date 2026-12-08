"""Opt-in immutable representation of one already checked/lowered function.

This is a freeze/thaw compatibility adapter, not a semantic cache or a proof of
ownership. Callers must run the normal checking, specialization, lifetime,
provenance, drop insertion and IR verification pipeline before capture. The
additional structural verification here cannot replace those passes.

Only the function's reachable graph is captured. Independent ProgramIR globals
(binding_info, analysis_stats, source_inputs, declarations and export tables) are
not included or authenticated. Existing numeric binding IDs are retained as
values, not stable declaration identities. There is deliberately no installation,
revision-selection, interning, hashing, cross-edit reuse or binding-remapping API.
Thawed functions can be reattached only with the original compatible checked
program context; a future trusted producer must establish any reuse authority.

All graph records are slot-frozen and contain only immutable values/handles.
Handles belong to their snapshot. Mutable aliases, including record state-dict
aliases, survive thaw; each thaw allocates its own mutable graph. Cycles and
unknown Python representations fail explicitly. No deserialization is supported.
"""
from dataclasses import dataclass

from affine import Affine
from frontend import Node, Token, Ty
from ir import ProgramIR
from ir_verify import verify_ir


class SnapshotError(ValueError):
    """The graph cannot be represented by this bounded compatibility adapter."""


@dataclass(frozen=True, slots=True)
class Handle:
    index: int

    def __post_init__(self):
        if type(self.index) is not int or self.index < 0:
            raise SnapshotError('A graph handle requires a nonnegative integer')


_ATOMS = (type(None), bool, int, float, str, bytes)


def _value(value):
    if type(value) not in _ATOMS and type(value) is not Handle:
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
_GRAPH_CLASSES = tuple(_MUTABLE_CLASSES) + (FrozenOrderedMapping, FrozenSequence, FrozenSet)


def _edges(record):
    if type(record) in _MUTABLE_CLASSES:
        yield record.fields
    elif type(record) is FrozenOrderedMapping:
        for key, value in record.items:
            yield key
            yield value
    else:
        yield from record.items


@dataclass(frozen=True, slots=True, eq=False)
class FunctionSnapshot:
    name: str
    root: Handle
    graph: tuple

    def __post_init__(self):
        if type(self.name) is not str or type(self.graph) is not tuple:
            raise TypeError('Function snapshots require a name and immutable graph tuple')
        if type(self.root) is not Handle:
            raise TypeError('Function snapshots require a root Handle')
        for record in self.graph:
            if type(record) not in _GRAPH_CLASSES:
                raise TypeError('Unsupported immutable graph record')
            for edge in _edges(record):
                if type(edge) is Handle and edge.index >= len(self.graph):
                    raise SnapshotError('Graph handle is outside its snapshot')
            if type(record) in _MUTABLE_CLASSES and type(self.resolve(record.fields)) is not FrozenOrderedMapping:
                raise SnapshotError('Record state must be an ordered mapping')
        if type(self.resolve(self.root)) is not FrozenNode:
            raise SnapshotError('Function snapshot root must be a node')

    def resolve(self, handle):
        """Inspect an immutable record in O(1); this grants no reuse authority."""
        if type(handle) is not Handle or handle.index >= len(self.graph):
            raise SnapshotError('Graph handle is outside its snapshot')
        return self.graph[handle.index]


class _Builder:
    def __init__(self):
        self.graph, self.seen, self.active = [], {}, set()

    def encode(self, value):
        kind = type(value)
        if kind in _ATOMS:
            return value
        if kind not in (*_RECORD_CLASSES, dict, list, tuple, set, frozenset):
            raise TypeError('Unsupported function snapshot value: ' + kind.__name__)
        identity = id(value)
        if identity in self.active:
            raise SnapshotError('Cyclic function snapshot graph')
        if identity in self.seen:
            return self.seen[identity]
        handle = Handle(len(self.graph))
        self.seen[identity] = handle
        self.graph.append(None)
        self.active.add(identity)
        if kind in _RECORD_CLASSES:
            # Capture the state dict as its own object, preserving aliases to it.
            record = _RECORD_CLASSES[kind](self.encode(vars(value)))
        elif kind is dict:
            record = FrozenOrderedMapping(tuple((self.encode(k), self.encode(v)) for k, v in value.items()))
        elif kind in (list, tuple):
            record = FrozenSequence(kind.__name__, tuple(self.encode(v) for v in value))
        else:
            record = FrozenSet(kind.__name__, frozenset(self.encode(v) for v in value))
        self.graph[handle.index] = record
        self.active.remove(identity)
        return handle


def freeze_function(ir, name):
    """Capture one function after normal full compilation; never select reuse.

    Program-global metadata stays outside this snapshot. Structural verification
    is an extra guard, not proof that the caller ran the required semantic passes.
    """
    if type(ir) is not ProgramIR or type(name) is not str:
        raise TypeError('freeze_function requires a lowered ProgramIR and function name')
    verify_ir(ir)
    function = ir.functions[name]
    if type(function) is not Node or function.kind != 'fn' or function.value != name:
        raise SnapshotError('Function name does not identify a lowered function')
    builder = _Builder()
    try:
        root = builder.encode(function)
        return FunctionSnapshot(name, root, tuple(builder.graph))
    except RecursionError as error:
        raise SnapshotError('Function snapshot exceeds the traversal depth limit') from error


def thaw_function(snapshot):
    """Rebuild one detached mutable function; do not install or remap bindings."""
    if type(snapshot) is not FunctionSnapshot:
        raise TypeError('thaw_function requires a FunctionSnapshot')
    memo, active = {}, set()

    def decode(value):
        if type(value) in _ATOMS:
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
    except RecursionError as error:
        raise SnapshotError('Function snapshot exceeds the traversal depth limit') from error
    if function.kind != 'fn' or function.value != snapshot.name:
        raise SnapshotError('Snapshot does not contain its named function')
    return function
