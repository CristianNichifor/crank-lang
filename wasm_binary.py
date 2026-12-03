"""Dependency-free core WebAssembly binary encoding for scalar functions.

OP maps instruction names to bytes (including prefixed scalar opcodes). Function
code excludes its final function end, but must include ends for nested blocks.
This is an encoder, not a bytecode type checker: raw code's stack discipline,
embedded indices and control structure must be validated by a WebAssembly engine.
Public index arguments are checked as u32; Module additionally checks declarations.
"""
import struct


VALTYPE = {'i32': b'\x7f', 'i64': b'\x7e', 'f32': b'\x7d', 'f64': b'\x7c'}
BLOCK_VOID = b'\x40'


def uleb(value):
    """Minimal unsigned LEB128; accepts arbitrary nonnegative Python integers."""
    if type(value) is not int or value < 0:
        raise ValueError('Unsigned LEB128 requires a nonnegative integer')
    encoded = bytearray()
    while True:
        byte = value & 0x7f
        value >>= 7
        encoded.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(encoded)


def sleb(value, bits=32):
    """Minimal signed LEB128, rejecting values outside the signed bit width."""
    if type(bits) is not int or bits < 1:
        raise ValueError('Signed LEB128 requires a positive bit width')
    if type(value) is not int or not -(1 << (bits - 1)) <= value < (1 << (bits - 1)):
        raise ValueError(f'Value is outside signed {bits}-bit range')
    encoded = bytearray()
    while True:
        byte = value & 0x7f
        value >>= 7
        done = (value == 0 and not byte & 0x40) or (value == -1 and byte & 0x40)
        encoded.append(byte | (0 if done else 0x80))
        if done:
            return bytes(encoded)


def _u32(value):
    if type(value) is not int or not 0 <= value < 1 << 32:
        raise ValueError('Index or length must be an unsigned 32-bit integer')
    return uleb(value)


def _type(name):
    if not isinstance(name, str) or name not in VALTYPE:
        raise ValueError(f'Unsupported Wasm scalar type: {name!r}')
    return VALTYPE[name]


OP = {name: bytes([code]) for name, code in {
    'unreachable': 0x00, 'nop': 0x01, 'block': 0x02, 'loop': 0x03,
    'if': 0x04, 'else': 0x05, 'end': 0x0b, 'br': 0x0c, 'br_if': 0x0d,
    'br_table': 0x0e, 'return': 0x0f, 'call': 0x10,
    'drop': 0x1a, 'select': 0x1b,
    'local.get': 0x20, 'local.set': 0x21, 'local.tee': 0x22,
    'i32.const': 0x41, 'i64.const': 0x42, 'f32.const': 0x43, 'f64.const': 0x44,
}.items()}

# Contiguous numeric opcode groups from the core binary instruction table.
for prefix, start, names in (
    ('i32', 0x45, 'eqz eq ne lt_s lt_u gt_s gt_u le_s le_u ge_s ge_u'),
    ('i64', 0x50, 'eqz eq ne lt_s lt_u gt_s gt_u le_s le_u ge_s ge_u'),
    ('f32', 0x5b, 'eq ne lt gt le ge'),
    ('f64', 0x61, 'eq ne lt gt le ge'),
    ('i32', 0x67, 'clz ctz popcnt add sub mul div_s div_u rem_s rem_u and or xor shl shr_s shr_u rotl rotr'),
    ('i64', 0x79, 'clz ctz popcnt add sub mul div_s div_u rem_s rem_u and or xor shl shr_s shr_u rotl rotr'),
    ('f32', 0x8b, 'abs neg ceil floor trunc nearest sqrt add sub mul div min max copysign'),
    ('f64', 0x99, 'abs neg ceil floor trunc nearest sqrt add sub mul div min max copysign'),
):
    OP.update({f'{prefix}.{name}': bytes([start + i]) for i, name in enumerate(names.split())})

for i, name in enumerate('''
    i32.wrap_i64 i32.trunc_f32_s i32.trunc_f32_u i32.trunc_f64_s i32.trunc_f64_u
    i64.extend_i32_s i64.extend_i32_u i64.trunc_f32_s i64.trunc_f32_u i64.trunc_f64_s i64.trunc_f64_u
    f32.convert_i32_s f32.convert_i32_u f32.convert_i64_s f32.convert_i64_u f32.demote_f64
    f64.convert_i32_s f64.convert_i32_u f64.convert_i64_s f64.convert_i64_u f64.promote_f32
    i32.reinterpret_f32 i64.reinterpret_f64 f32.reinterpret_i32 f64.reinterpret_i64
    i32.extend8_s i32.extend16_s i64.extend8_s i64.extend16_s i64.extend32_s
'''.split()):
    OP[name] = bytes([0xa7 + i])
for i, name in enumerate('''
    i32.trunc_sat_f32_s i32.trunc_sat_f32_u i32.trunc_sat_f64_s i32.trunc_sat_f64_u
    i64.trunc_sat_f32_s i64.trunc_sat_f32_u i64.trunc_sat_f64_s i64.trunc_sat_f64_u
'''.split()):
    OP[name] = b'\xfc' + uleb(i)


def local_get(index):
    return OP['local.get'] + _u32(index)


def local_set(index):
    return OP['local.set'] + _u32(index)


def local_tee(index):
    return OP['local.tee'] + _u32(index)


def call(index):
    return OP['call'] + _u32(index)


def const(value, wasm_type):
    """Encode a scalar constant; integers also accept unsigned bit patterns.

    For example const(0xffffffff, 'i32') encodes the same bits as const(-1, 'i32').
    Floats use IEEE little-endian bytes and preserve signed zero.
    """
    _type(wasm_type)
    if wasm_type in {'i32', 'i64'}:
        bits = 32 if wasm_type == 'i32' else 64
        if type(value) is not int or not -(1 << (bits - 1)) <= value < 1 << bits:
            raise ValueError(f'Constant is outside {wasm_type} signed/unsigned range')
        if value >= 1 << (bits - 1):
            value -= 1 << bits
        payload = sleb(value, bits)
    else:
        if type(value) not in (int, float):
            raise ValueError('Floating constant requires a number')
        try:
            payload = struct.pack('<f' if wasm_type == 'f32' else '<d', value)
        except (OverflowError, struct.error) as error:
            raise ValueError(f'Constant cannot be represented as {wasm_type}') from error
    return OP[wasm_type + '.const'] + payload


def _vector(items):
    return _u32(len(items)) + b''.join(items)


def _section(identifier, payload):
    return bytes([identifier]) + _u32(len(payload)) + payload


class Module:
    """Declare all signatures before emitting forward calls; define in any order."""
    def __init__(self):
        self._signatures = []
        self._signature_indices = {}
        self._functions = []
        self._bodies = {}
        self._exports = {}

    def _index(self, index):
        _u32(index)
        if index >= len(self._functions):
            raise ValueError(f'Undeclared function index: {index}')

    def _export_name(self, name):
        if not isinstance(name, str):
            raise ValueError('Export name must be a string')
        try:
            name.encode('utf-8')
        except UnicodeEncodeError as error:
            raise ValueError('Export name must be valid UTF-8') from error
        if name in self._exports:
            raise ValueError(f'Duplicate export name: {name!r}')

    def declare_function(self, params: tuple[str, ...], result: str | None,
                         export: str | None = None) -> int:
        params = tuple(params)
        for ty in params:
            _type(ty)
        if result is not None:
            _type(result)
        if export is not None:
            self._export_name(export)
        signature = (params, result)
        if signature not in self._signature_indices:
            self._signature_indices[signature] = len(self._signatures)
            self._signatures.append(signature)
        index = len(self._functions)
        _u32(index)
        self._functions.append(self._signature_indices[signature])
        if export is not None:
            self._exports[export] = index
        return index

    def define_function(self, index: int, locals: tuple[str, ...], code: bytes):
        self._index(index)
        if index in self._bodies:
            raise ValueError(f'Function {index} is already defined')
        locals = tuple(locals)
        for ty in locals:
            _type(ty)
        if not isinstance(code, bytes):
            raise ValueError('Function code must be bytes')
        params, _ = self._signatures[self._functions[index]]
        _u32(len(params) + len(locals))
        # Group only adjacent equal types; reordering would change local indices.
        groups = []
        for ty in locals:
            if groups and groups[-1][1] == ty:
                groups[-1] = (groups[-1][0] + 1, ty)
            else:
                groups.append((1, ty))
        declarations = _vector([_u32(count) + _type(ty) for count, ty in groups])
        self._bodies[index] = declarations + code + OP['end']

    def export_function(self, name: str, index: int):
        self._index(index)
        self._export_name(name)
        self._exports[name] = index

    def encode(self) -> bytes:
        missing = [i for i in range(len(self._functions)) if i not in self._bodies]
        if missing:
            raise ValueError(f'Undefined function bodies: {missing}')
        data = b'\x00asm\x01\x00\x00\x00'
        if self._signatures:
            signatures = [b'\x60' + _vector([_type(t) for t in params])
                          + _vector([] if result is None else [_type(result)])
                          for params, result in self._signatures]
            data += _section(1, _vector(signatures))
        if self._functions:
            data += _section(3, _vector([_u32(i) for i in self._functions]))
        if self._exports:
            exports = []
            for name, index in self._exports.items():
                raw = name.encode('utf-8')
                exports.append(_u32(len(raw)) + raw + b'\x00' + _u32(index))
            data += _section(7, _vector(exports))
        if self._functions:
            data += _section(10, _vector([_u32(len(self._bodies[i])) + self._bodies[i]
                                         for i in range(len(self._functions))]))
        return data
