"""Explicit storage representations for the current C backend.

Use ``BackendLayouts(ir.records).representation(ty)`` for target-independent
structure and ``.layout(ty, 'wasm32' | 'native64')`` for byte layout. Layout.dump()
is JSON serializable; Layout.offset('payload', 'v_2', 'f_x') resolves nested C
member offsets. These are storage layouts, not function calling conventions.
Native64 describes the conventional 64-bit C ABI (8-byte pointers and alignment).
Void has a representation but deliberately has no object layout.
"""
from dataclasses import dataclass
from typing import TypeAlias
from crank_lang.backends.shared.backend_cleanup import DestructionPlans
from crank_lang.frontend.error_data import carries_data, word_type
from crank_lang.frontend.frontend import Ty, VOID, niche_tag, NICHE_EMPTY
from crank_lang.integer_types import INTEGER_TYPES


@dataclass(frozen=True)
class Scalar:
    name: str
    ctype: str
    size: int
    alignment: int


@dataclass(frozen=True)
class Pointer:
    # Keep the language type symbolic: pointers do not require a complete pointee.
    pointee: Ty
    const: bool = False


@dataclass(frozen=True)
class Reference:
    ty: Ty


@dataclass(frozen=True)
class Field:
    name: str
    representation: 'Representation'
    alignment: int = 1  # align(N) of a record field: at least N, never below the type's own


@dataclass(frozen=True)
class Struct:
    fields: tuple[Field, ...]


@dataclass(frozen=True)
class Union:
    fields: tuple[Field, ...]


@dataclass(frozen=True)
class Array:
    element: 'Representation'
    count: int  # Physical C count, including the empty-array sentinel element.


Representation: TypeAlias = Scalar | Pointer | Struct | Union | Array | Reference


@dataclass(frozen=True)
class Target:
    name: str
    pointer_size: int
    pointer_alignment: int


WASM32 = Target('wasm32', 4, 4)
NATIVE64 = Target('native64', 8, 8)
TARGETS = {t.name: t for t in (WASM32, NATIVE64)}


@dataclass(frozen=True)
class FieldLayout:
    name: str
    offset: int
    layout: 'Layout'


@dataclass(frozen=True)
class Layout:
    kind: str
    size: int
    alignment: int
    fields: tuple[FieldLayout, ...] = ()
    element: 'Layout | None' = None
    count: int | None = None

    @property
    def stride(self):
        """Array element stride in bytes (None for nonarrays)."""
        return self.element.size if self.element is not None else None

    def offset(self, *path: str | int) -> int:
        """Byte offset of nested C members/physical array indices; empty path is 0."""
        result, current = 0, self
        for component in path:
            if isinstance(component, int):
                if current.element is None or not 0 <= component < current.count:
                    raise IndexError(component)
                result += component * current.stride
                current = current.element
            else:
                member = next((f for f in current.fields if f.name == component), None)
                if member is None:
                    # A member of an unnamed union belongs to the struct around it, as in C.
                    unnamed = next((f for f in current.fields if not f.name), None)
                    if unnamed is None: raise KeyError(component)
                    result, member = result + unnamed.offset, next((f for f in unnamed.layout.fields if f.name == component), None)
                    if member is None: raise KeyError(component)
                result += member.offset
                current = member.layout
        return result

    def dump(self):
        result = dict(kind=self.kind, size=self.size, alignment=self.alignment)
        if self.kind in {'struct', 'union'}:
            result['fields'] = [dict(name=f.name, offset=f.offset, layout=f.layout.dump())
                                for f in self.fields]
        if self.element is not None:
            result.update(count=self.count, stride=self.stride, element=self.element.dump())
        return result


SCALARS = {name: Scalar(name, ctype, size, size or 1) for name, ctype, size in (
    *((row.name, row.c_name, row.bits // 8) for row in INTEGER_TYPES.values()),
    ('bool', 'uni_u8', 1), ('f32', 'float', 4), ('f64', 'double', 8),
    ('void', 'void', 0), ('Arena', 'uni_u64', 8), ('NativeAllocator', 'uni_u64', 8), ('Allocator', 'uni_u64', 8), ('SystemAllocator', 'uni_u64', 8),
)}
STRING = Struct((Field('data', Pointer(Ty('char'), const=True)),
                 Field('len', SCALARS['u64'])))


def _align(size, alignment):
    return (size + alignment - 1) // alignment * alignment


def _target(target: str | Target) -> Target:
    """The canonical Target for a name or an equal Target value."""
    if target is NATIVE64 or target is WASM32:
        return target
    if isinstance(target, str):
        try:
            return TARGETS[target]
        except KeyError:
            raise ValueError(f'Unsupported layout target: {target}') from None
    for known in (WASM32, NATIVE64):
        if target == known:
            return known
    raise ValueError(f'Unsupported layout target: {target}')


def calculate_layout(rep: Representation, target: str | Target, resolve=None) -> Layout:
    """Calculate storage layout; resolve maps Ty to Representation when needed.

    Completed references are shared within this call and by-value cycles fail
    explicitly. Use BackendLayouts.layout for caching across calls.
    """
    return _calculate_layout(rep, _target(target), resolve, {}, set())


def _calculate_layout(rep, target, resolve, cache, active):
    # cache and active belong to this one target, so the type alone is the key.
    if isinstance(rep, Reference):
        if resolve is None:
            raise ValueError('Reference layout requires a type resolver')
        key = rep.ty
        result = cache.get(key)
        if result is not None:
            return result
        if key in active:
            raise ValueError(f'Recursive by-value representation: {rep.ty}')
        active.add(key)
        try:
            result = _calculate_layout(resolve(rep.ty), target, resolve, cache, active)
            cache[key] = result
            return result
        finally:
            active.remove(key)
    if isinstance(rep, Scalar):
        if not rep.size:
            raise ValueError('void has no object layout')
        return Layout('scalar', rep.size, rep.alignment)
    if isinstance(rep, Pointer):
        return Layout('pointer', target.pointer_size, target.pointer_alignment)
    if isinstance(rep, Array):
        if type(rep.count) is not int or rep.count < 1:
            raise ValueError('C arrays require a positive concrete physical count')
        element = _calculate_layout(rep.element, target, resolve, cache, active)
        return Layout('array', element.size * rep.count, element.alignment,
                      element=element, count=rep.count)
    if isinstance(rep, (Struct, Union)):
        if not rep.fields:
            raise ValueError('Empty C aggregates require an explicit sentinel field')
        size, alignment, fields = 0, 1, []
        names = set()
        struct = isinstance(rep, Struct)
        for field in rep.fields:
            name = field.name
            if name in names:
                raise ValueError(f'Duplicate representation field: {name}')
            names.add(name)
            member = _calculate_layout(field.representation, target, resolve, cache, active)
            member_alignment = member.alignment
            if field.alignment > member_alignment:
                member_alignment = field.alignment
            if struct:
                offset = (size + member_alignment - 1) // member_alignment * member_alignment
                size = offset + member.size
            else:
                offset = 0
                if member.size > size:
                    size = member.size
            if member_alignment > alignment:
                alignment = member_alignment
            fields.append(FieldLayout(name, offset, member))
        return Layout('struct' if struct else 'union',
                      _align(size, alignment), alignment, tuple(fields))
    raise TypeError(f'Unknown representation: {rep!r}')



class BackendLayouts:
    """One registry per concrete IR; do not mutate records after constructing it."""
    def __init__(self, records=None, destruction=None):
        self.records = records if records is not None else {}
        self._destruction = destruction or DestructionPlans(self.records)
        self._representations = {}
        self._error_payloads = {}
        # One table per target, keyed by type: a repeated request hashes the
        # type once and builds nothing.
        self._layouts = {target: {} for target in TARGETS}
        self._active = set()

    def result_carries_data(self, ty: Ty) -> bool:
        """All E!T results share the same payload decision for E in this IR."""
        if ty.name != "error" or not isinstance(ty.size, Ty) or ty.size.elem is not None:
            return False
        enum = ty.size
        found = self._error_payloads.get(enum.name)
        if found is None:
            found = self._error_payloads[enum.name] = carries_data(self.records, enum)
        return found

    def representation(self, ty: Ty) -> Representation:
        rep = self._representations.get(ty)
        if rep is not None:
            return rep
        if ty in self._active:
            raise ValueError(f'Recursive by-value representation: {ty}')
        self._active.add(ty)
        try:
            rep = self._representation(ty)
            self._representations[ty] = rep
            return rep
        finally:
            self._active.remove(ty)

    def _representation(self, ty):
        if ty.name in ('Ptr', 'MutPtr', 'NullablePtr', 'NullableMutPtr') and len(ty.args) == 1:
            # base:c raw pointer: one machine word; the pointee stays symbolic.
            return Pointer(Ty('u8'), const=ty.name in ('Ptr', 'NullablePtr'))
        if ty.name == 'CFn' and len(ty.args) == 1:
            return Pointer(ty.args[0], const=True)
        if ty.name == 'fn' and ty.size is None:
            # A non-capturing function value is a bare code address.
            return Pointer(ty, const=True)
        if ty.name == 'EnvPtr':
            # An own fn environment word: an untyped arena address.
            return Pointer(Ty('u8'))
        if ty.name == 'ref':
            if ty.elem is None:
                raise ValueError('Missing reference pointee type')
            return Pointer(ty.elem, const=True)
        if ty.name in SCALARS:
            return SCALARS[ty.name]
        if ty.name == 'str':
            return STRING
        if ty.name == 'ByteBuilder':
            return Struct((Field('data', Pointer(Ty('u8'))), Field('len', SCALARS['u64']),
                           Field('capacity', SCALARS['u64'])))
        if ty.name in {'array', 'slice', 'buffer', 'error'} and ty.elem is None:
            raise ValueError(f'Missing element type: {ty.name}')
        if ty.name == 'array':
            if type(ty.size) is not int or ty.size < 0:
                raise ValueError(f'Array length must be concrete and nonnegative: {ty}')
            return Struct((Field('data', Array(Reference(ty.elem), max(1, ty.size))),))
        if ty.name in {'slice', 'buffer'}:
            fields = (Field('data', Pointer(ty.elem)), Field('len', SCALARS['u64']))
            if ty.name == 'buffer':
                fields += (Field('capacity', SCALARS['u64']),)
            return Struct(fields)
        if ty.name == 'error':
            # The flag word holds the error code, 0 for success.
            value = Field('value', Reference(ty.elem if ty.elem != VOID else Ty('u8')))
            if self.result_carries_data(ty):
                # A failure keeps the data of its error where a success keeps the value.
                value = Field('', Union((value, Field('data', Reference(word_type(self.records, ty.size))))))
            return Struct((Field('failed', SCALARS['u32']), value))
        if ty.name in self.records:
            record = self.records[ty.name]
            if record.kind == 'enum':
                niche = niche_tag(record)
                if niche:
                    # SPEC "Niche enum layout": the id word carries the variant.
                    # A union member may alias anything in C, so a store of the
                    # word would make Clang load the slab's data pointer again.
                    payload = Struct((Field(f'v_{niche}', Reference(record.children[niche - 1].attrs['type'])),))
                    return Struct((Field('payload', payload),))
                fields = tuple(Field(f'v_{i}', Reference(v.attrs['type']))
                               for i, v in enumerate(record.children, 1) if v.attrs['type'] != VOID)
                payload = Union(fields or (Field('empty', SCALARS['u8']),))
                return Struct((Field('tag', SCALARS['u32']), Field('payload', payload)))
            fields = tuple(Field(f'f_{f.value}', Reference(f.attrs['type']), f.attrs.get('align', 1))
                           for f in record.children)
            return Struct(fields or (Field('empty', SCALARS['u8']),))
        raise ValueError(f'No C representation for {ty}')

    def layout(self, ty: Ty, target: str | Target) -> Layout:
        """Return a shared immutable layout cached by concrete type and target."""
        target = _target(target)
        cache = self._layouts[target.name]
        layout = cache.get(ty)
        if layout is not None:
            return layout
        return _calculate_layout(Reference(ty), target, self.representation, cache, set())
