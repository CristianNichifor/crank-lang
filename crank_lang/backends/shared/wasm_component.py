"""Canonical ABI shapes of exports, and a component binary around one core module.

Written against the component model repository, main branch, read on 2026-12-16:
  design/mvp/CanonicalABI.md: alignment, elem_size, discriminant_type, flatten_type,
    flatten_variant with join, flatten_functype (MAX_FLAT_PARAMS = 16,
    MAX_FLAT_RESULTS = 1), store_list_into_range (realloc(0, 0, alignment, bytes), also
    for no bytes), canon lift (memory and realloc are required options when used).
  design/mvp/Binary.md: preamble (version 0x0d, layer 1), section numbers, core:instance,
    alias, defvaltype and functype, canon lift with canonopt, export.

A value type is a primitive name of PRIMITIVES, or a List, Record, Enum or Result.
An Export describes one function. component_world of frontend/export_surface.py
describes the exports of a program, with the names of module.wit, and hands them to
the backends and to encode_component.
"""
from dataclasses import dataclass

from crank_lang.backends.direct_wasm.wasm_binary import sleb, uleb
from crank_lang.integer_types import FIXED_WIDTH_INTEGERS, INTEGER_TYPES, WIT_INTEGERS

MAX_FLAT_PARAMS, MAX_FLAT_RESULTS = 16, 1
REALLOC = "cabi_realloc"

# name: (primvaltype opcode, bytes in memory, core type). The integer opcodes run down
# from s8 0x7e: two per doubling of the width, the unsigned one after the signed.
PRIMITIVES = {
    "bool": (0x7f, 1, "i32"),
    **{WIT_INTEGERS[name]: (0x7e - 2 * (row.bits.bit_length() - 4) - (not row.signed), row.bits // 8, row.wasm_value)
       for name, row in INTEGER_TYPES.items() if name in FIXED_WIDTH_INTEGERS},
    "f32": (0x76, 4, "f32"), "f64": (0x75, 8, "f64")}


@dataclass(frozen=True)
class List:
    element: object


@dataclass(frozen=True)
class Record:
    name: str
    fields: tuple  # of (label, type)


@dataclass(frozen=True)
class Enum:
    name: str
    labels: tuple


@dataclass(frozen=True)
class Result:
    ok: object  # a type or None
    error: object


@dataclass(frozen=True)
class Export:
    name: str  # in the world, kebab-case
    core_name: str  # of the core function that follows the canonical ABI
    params: tuple  # of (label, type)
    result: object  # a type or None


def align_to(offset, alignment): return (offset + alignment - 1) // alignment * alignment


def discriminant_size(cases):
    """Bytes of the smallest unsigned integer that counts the cases."""
    if not 0 < cases < 1 << 32: raise ValueError("a variant has between 1 and 2^32 - 1 cases")
    return 1 if cases <= 1 << 8 else 2 if cases <= 1 << 16 else 4


def _cases(ty): return [t for t in (ty.ok, ty.error)]


def alignment(ty):
    if isinstance(ty, str): return PRIMITIVES[ty][1]
    if isinstance(ty, List): return 4
    if isinstance(ty, Record): return max(alignment(t) for _, t in ty.fields)
    if isinstance(ty, Enum): return discriminant_size(len(ty.labels))
    return max([1, *(alignment(t) for t in _cases(ty) if t is not None)])


def payload_offset(ty):
    """Where the value of a case of a result starts."""
    return align_to(1, max([1, *(alignment(t) for t in _cases(ty) if t is not None)]))


def field_offsets(ty):
    offsets, at = [], 0
    for _, field in ty.fields:
        at = align_to(at, alignment(field))
        offsets.append(at)
        at += size(field)
    return offsets


def size(ty):
    if isinstance(ty, str): return PRIMITIVES[ty][1]
    if isinstance(ty, List): return 8
    if isinstance(ty, Record): return align_to(field_offsets(ty)[-1] + size(ty.fields[-1][1]), alignment(ty))
    if isinstance(ty, Enum): return discriminant_size(len(ty.labels))
    return align_to(payload_offset(ty) + max([0, *(size(t) for t in _cases(ty) if t is not None)]), alignment(ty))


def _join(a, b):
    if a == b: return a
    return "i32" if {a, b} == {"i32", "f32"} else "i64"


def flatten(ty):
    """The core value types of one value."""
    if isinstance(ty, str): return [PRIMITIVES[ty][2]]
    if isinstance(ty, List): return ["i32", "i32"]
    if isinstance(ty, Record): return [core for _, field in ty.fields for core in flatten(field)]
    if isinstance(ty, Enum): return ["i32"]
    flat = []
    for case in _cases(ty):
        for i, core in enumerate(flatten(case) if case is not None else []):
            if i < len(flat): flat[i] = _join(flat[i], core)
            else: flat.append(core)
    return ["i32", *flat]


def flat_params(export): return [core for _, ty in export.params for core in flatten(ty)]


def result_in_memory(export):
    """Whether the core function returns the address of its result instead of the value."""
    return export.result is not None and len(flatten(export.result)) > MAX_FLAT_RESULTS


def core_signature(export):
    """(parameter types, result type or None) of the lifted core function."""
    params = flat_params(export)
    if len(params) > MAX_FLAT_PARAMS: raise ValueError(f"{export.name} has more than {MAX_FLAT_PARAMS} flattened parameters")
    if export.result is None: return tuple(params), None
    return tuple(params), "i32" if result_in_memory(export) else flatten(export.result)[0]


def _has_list(ty):
    if isinstance(ty, List): return True
    if isinstance(ty, Record): return any(_has_list(t) for _, t in ty.fields)
    return isinstance(ty, Result) and any(t is not None and _has_list(t) for t in _cases(ty))


def needs_realloc(exports): return any(_has_list(ty) for export in exports for _, ty in export.params)


def needs_memory(exports):
    return needs_realloc(exports) or any(result_in_memory(e) or e.result is not None and _has_list(e.result) for e in exports)


# --- the binary

PREAMBLE = b"\0asm\x0d\0\x01\0"
SECTION = {"core module": 1, "core instance": 2, "alias": 6, "type": 7, "canon": 8, "import": 10, "export": 11}
_CORE_FUNC, _CORE_MEMORY, _FUNC, _TYPE = b"\0\0", b"\0\x02", b"\x01", b"\x03"


def _name(text):
    data = text.encode()
    return uleb(len(data)) + data


def _vec(items): return uleb(len(items)) + b"".join(items)


def section(kind, payload): return bytes([SECTION[kind]]) + uleb(len(payload)) + payload


class _Component:
    def __init__(self):
        self.items, self.types, self.funcs, self.named, self.names = [], 0, 0, {}, set()

    def add(self, kind, item): self.items.append((kind, item))

    def export(self, name, sort, index):
        if name in self.names: raise ValueError(f"a component exports {name} twice")
        self.names.add(name)
        self.add("export", b"\0" + _name(name) + sort + uleb(index) + b"\0")

    def define(self, encoded):
        self.add("type", encoded)
        self.types += 1
        return self.types - 1

    def valtype(self, ty):
        """A primitive opcode or a type index; an index is a non-negative s33."""
        if isinstance(ty, str): return bytes([PRIMITIVES[ty][0]])
        if ty in self.named: return sleb(self.named[ty], 33)
        if isinstance(ty, List): index = self.define(b"\x70" + self.valtype(ty.element))
        elif isinstance(ty, Result):
            index = self.define(b"\x6a" + b"".join(b"\0" if case is None else b"\x01" + self.valtype(case) for case in _cases(ty)))
        else:
            if isinstance(ty, Record): body = b"\x72" + _vec([_name(label) + self.valtype(field) for label, field in ty.fields])
            else: body = b"\x6d" + _vec([_name(label) for label in ty.labels])
            if any(other.name == ty.name for other in self.named if not isinstance(other, (List, Result))):
                raise ValueError(f"a component has two types named {ty.name}")
            # A record or enum in the type of an export must itself be exported; the export is a new type index.
            self.export(ty.name, _TYPE, self.define(body))
            index = self.types
            self.types += 1
        self.named[ty] = index
        return sleb(index, 33)

    def encode(self):
        out, at = PREAMBLE, 0
        while at < len(self.items):
            kind, end = self.items[at][0], at
            while end < len(self.items) and self.items[end][0] == kind: end += 1
            items = [item for _, item in self.items[at:end]]
            out += section(kind, items[0] if kind == "core module" else _vec(items))
            at = end
        return out


def _imports(core_module):
    """Whether a core module has an import section with entries."""
    from crank_lang.backends.direct_wasm.wasm_binary import _read_uleb
    at = 8
    while at < len(core_module):
        kind = core_module[at]
        length, at = _read_uleb(core_module, at + 1)
        if kind == 2: return _read_uleb(core_module, at)[0] > 0
        at += length
    return False


def encode_component(core_module, exports, *, memory="memory", realloc=REALLOC):
    """A component that instantiates core_module, which imports nothing, and lifts each export of it."""
    if _imports(core_module): raise ValueError("a component is built around a core module without imports")
    component = _Component()
    component.add("core module", bytes(core_module))
    component.add("core instance", b"\0" + uleb(0) + _vec([]))
    return _lift_exports(component, exports, memory, realloc, 0, 0)


def _lift_exports(component, exports, memory, realloc, instance, first_func):
    def alias(sort, name): component.add("alias", sort + b"\x01" + uleb(instance) + _name(name))
    for export in exports: alias(_CORE_FUNC, export.core_name)
    options = []
    if needs_memory(exports):
        alias(_CORE_MEMORY, memory)
        options.append(b"\x03" + uleb(0))
    if needs_realloc(exports):
        alias(_CORE_FUNC, realloc)
        options.append(b"\x04" + uleb(first_func + len(exports)))
    for index, export in enumerate(exports, first_func):
        core_signature(export)
        params = _vec([_name(label) + component.valtype(ty) for label, ty in export.params])
        result = b"\x01\0" if export.result is None else b"\0" + component.valtype(export.result)
        component.add("canon", b"\0\0" + uleb(index) + _vec(options) + uleb(component.define(b"\x40" + params + result)))
        # The lifted function and its export each take a function index.
        component.export(export.name, _FUNC, component.funcs)
        component.funcs += 2
    return component.encode()
