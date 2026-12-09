"""Private pilot of backwards liveness over a shared immutable scalar shape.

No normal lowering path imports this module. The pilot runs the real binding
and liveness passes, then writes legacy liveness fields onto request-owned IR
for downstream passes. It neither replaces nor participates in replay caches.
"""
from dataclasses import dataclass

from checked_dependencies import _is_digest, _source_metadata
from frontend import Node, Ty
from liveness import Bindings, live_block


@dataclass(frozen=True, slots=True)
class _ScalarNode:
    kind: str
    value: str | int | None
    children: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class _ScalarBody:
    nodes: tuple[_ScalarNode, ...]
    params: tuple[int, ...]
    statements: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class _Projection:
    """The owned half of the bridge, never part of the shared shape."""
    shape: _ScalarBody
    nodes: tuple[Node, ...]
    bindings: tuple[int | None, ...]


_SCHEMA = {
    'param': (0, {'type', 'mutable', 'comptime', 'binding'}),
    'bind': (1, {'type', 'mutable', 'resolved', 'binding'}),
    'return': (1, set()),
    'name': (0, {'resolved', 'binding'}),
    'literal': (0, {'resolved'}),
    'binary': (2, {'resolved'}),
}
_EXPRESSIONS = frozenset({'name', 'literal', 'binary'})
_LIVE_FIELDS = ('live_after', 'deferred_live', 'live_before')
_FUNCTION_FIELDS = frozenset({
    'params', 'return', 'using', 'constraints', 'module_id', 'export', 'public_name',
    'source_declaration_id', 'function_instance_id', 'source_signature_sha256',
    'source_body_sha256', 'source_location_sha256', 'source_spelling_sha256',
})


class _UnsupportedShape(Exception):
    pass


def _require(condition):
    if not condition:
        raise _UnsupportedShape


def _i32(value):
    return (type(value) is Ty and value.name == 'i32' and value.elem is None
            and value.size is None and type(value.args) is tuple and not value.args)


def _project(function):
    """Project a bound scalar function, declining everything outside the pilot."""
    nodes, shapes, bindings = [], [], []
    seen = set()

    def claim(value, kind):
        _require(type(value) is kind and id(value) not in seen)
        seen.add(id(value))

    def visit(node, kinds):
        claim(node, Node)
        claim(node.attrs, dict)
        claim(node.children, list)
        kind, value, attrs = node.kind, node.value, node.attrs
        _require(type(kind) is str and kind in kinds)
        arity, keys = _SCHEMA[kind]
        _require(len(node.children) == arity and attrs.keys() == keys)
        binding = attrs.get('binding')
        if 'binding' in keys:
            _require(type(binding) is int and binding >= 0)
        if kind in {'param', 'bind', 'name'}:
            _require(type(value) is str and value != 'context')
        if kind == 'param':
            _require(_i32(attrs['type']) and attrs['comptime'] is False)
        if kind in {'param', 'bind'}:
            _require(attrs['mutable'] is False)
        if kind == 'bind':
            _require(attrs['type'] is None or _i32(attrs['type']))
        if 'resolved' in keys:
            _require(_i32(attrs['resolved']))
        if kind == 'literal':
            _require(type(value) is int)
        elif kind == 'binary':
            _require(type(value) is str and value in {'+', '-', '*'})
        elif kind == 'return':
            _require(value is None)

        index = len(nodes)
        nodes.append(node)
        bindings.append(binding)
        shapes.append(None)
        children = tuple(visit(child, _EXPRESSIONS) for child in node.children)
        shapes[index] = _ScalarNode(kind, value, children)
        return index

    try:
        claim(function, Node)
        claim(function.attrs, dict)
        claim(function.children, list)
        attrs = function.attrs
        _require(function.kind == 'fn' and type(function.value) is str
                 and attrs.keys() <= _FUNCTION_FIELDS
                 and _i32(attrs.get('return')) and attrs.get('using') is None)
        constraints = attrs.get('constraints')
        claim(constraints, list)
        _require(not constraints)
        # A plain unstamped lowered function could be an instantiated generic
        # with its compile-time parameters removed. Decline it rather than
        # inferring provenance from the generated spelling.
        metadata = _source_metadata(function, require_instance=True)
        _require(metadata is not None and not metadata[1][1])
        for field, kind in (('module_id', int), ('export', bool), ('public_name', str)):
            _require(field not in attrs or type(attrs[field]) is kind)
        _require('source_spelling_sha256' not in attrs or _is_digest(attrs['source_spelling_sha256']))
        params = attrs.get('params')
        claim(params, list)
        param_slots = tuple(visit(node, ('param',)) for node in params)
        _require(bool(function.children))
        statements = tuple(visit(node, ('return',) if index == len(function.children) - 1 else ('bind',))
                           for index, node in enumerate(function.children))
    except (_UnsupportedShape, RecursionError):
        return None
    return _Projection(_ScalarBody(tuple(shapes), param_slots, statements), tuple(nodes), tuple(bindings))


class _LiveView:
    """Present only the node operations used by live_block for this shape."""
    __slots__ = ('_body', '_slot', '_bindings', '_facts')

    def __init__(self, body, slot, bindings, facts):
        self._body, self._slot = body, slot
        self._bindings, self._facts = bindings, facts

    @property
    def kind(self):
        return self._body.nodes[self._slot].kind

    @property
    def children(self):
        return tuple(_LiveView(self._body, child, self._bindings, self._facts)
                     for child in self._body.nodes[self._slot].children)

    @property
    def attrs(self):
        return self

    def __contains__(self, key):
        return key == 'binding' and self._bindings[self._slot] is not None

    def __getitem__(self, key):
        if key in self:
            return self._bindings[self._slot]
        raise KeyError(key)

    def get(self, key, default=None):
        return self[key] if key in self else default

    def __setitem__(self, key, value):
        if key not in _LIVE_FIELDS:
            raise KeyError(key)
        self._facts.setdefault(self._slot, {})[key] = tuple(value)


def _solve(shape, bindings):
    facts = {}
    live_block(tuple(_LiveView(shape, slot, bindings, facts) for slot in shape.statements))
    return facts


def _analyze_liveness_with_sidecars(ir, *, stable=False):
    """Opt in at the existing liveness boundary, with the normal fallback."""
    if type(stable) is not bool:
        raise TypeError('stable must be a boolean')
    Bindings(ir, stable=stable).run()
    for function in ir.functions.values():
        projected = _project(function)
        if projected is None:
            live_block(function.children)
            continue
        facts = _solve(projected.shape, projected.bindings)
        for slot, fields in facts.items():
            owned = projected.nodes[slot]
            for name in _LIVE_FIELDS:
                owned.attrs[name] = list(fields[name])
