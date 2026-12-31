"""Dependency-free core WebAssembly binary encoding for functions, imports, globals and one memory.

OP maps instruction names to bytes (including prefixed scalar opcodes). Function
code excludes its final function end, but must include ends for nested blocks.
This is an encoder, not a bytecode type checker: raw code's stack discipline,
embedded indices and control structure must be validated by a WebAssembly engine.
Public index arguments are checked as u32; Module additionally checks declarations.
"""
import struct


VALTYPE = {'i32': b'\x7f', 'i64': b'\x7e', 'f32': b'\x7d', 'f64': b'\x7c'}
BLOCK_VOID = b'\x40'


# Most indices, offsets and constants a module holds fit one LEB128 byte:
# unsigned 0..127 is the byte itself, signed -64..63 its low seven bits. These
# immutable tables give those encodings without building a bytearray.
_ONE_BYTE = tuple(bytes((value,)) for value in range(128))


def uleb(value):
    """Minimal unsigned LEB128; accepts arbitrary nonnegative Python integers."""
    if type(value) is not int or value < 0:
        raise ValueError('Unsigned LEB128 requires a nonnegative integer')
    if value < 128:
        return _ONE_BYTE[value]
    if value < 16384:
        return bytes((value & 0x7f | 0x80, value >> 7))
    encoded = bytearray()
    while value >= 128:
        encoded.append(value & 0x7f | 0x80)
        value >>= 7
    encoded.append(value)
    return bytes(encoded)


def _signed(value):
    """Minimal signed LEB128 of an integer the caller has range-checked."""
    if -64 <= value < 64:
        return _ONE_BYTE[value & 0x7f]
    encoded = bytearray()
    # The last byte holds a value whose sign bit is bit 6 of its seven bits.
    while not -64 <= value < 64:
        encoded.append(value & 0x7f | 0x80)
        value >>= 7
    encoded.append(value & 0x7f)
    return bytes(encoded)


def sleb(value, bits=32):
    """Minimal signed LEB128, rejecting values outside the signed bit width."""
    if type(bits) is not int or bits < 1:
        raise ValueError('Signed LEB128 requires a positive bit width')
    if type(value) is not int or not -(1 << (bits - 1)) <= value < (1 << (bits - 1)):
        raise ValueError(f'Value is outside signed {bits}-bit range')
    return _signed(value)


def _read_uleb(data, position):
    value = shift = 0
    while True:
        byte = data[position]
        position += 1
        value |= (byte & 0x7f) << shift
        if byte < 0x80:
            return value, position
        shift += 7


def _code_start(body):
    """Skip the local declarations emitted by define_function."""
    groups, position = _read_uleb(body, 0)
    for _ in range(groups):
        position = _read_uleb(body, position)[1] + 1  # count and one-byte type
    return position


def _u32(value):
    if type(value) is not int or not 0 <= value < 1 << 32:
        raise ValueError('Index or length must be an unsigned 32-bit integer')
    if value < 128:
        return _ONE_BYTE[value]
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
    'global.get': 0x23, 'global.set': 0x24,
    'memory.size': 0x3f, 'memory.grow': 0x40,
    'i32.const': 0x41, 'i64.const': 0x42, 'f32.const': 0x43, 'f64.const': 0x44,
}.items()}

# Alignment immediates are log2(bytes), bounded by the accessed storage width.
_MEMORY_ALIGNMENTS = {}
for i, (name, alignment) in enumerate((
    ('i32.load', 2), ('i64.load', 3), ('f32.load', 2), ('f64.load', 3),
    ('i32.load8_s', 0), ('i32.load8_u', 0), ('i32.load16_s', 1), ('i32.load16_u', 1),
    ('i64.load8_s', 0), ('i64.load8_u', 0), ('i64.load16_s', 1), ('i64.load16_u', 1),
    ('i64.load32_s', 2), ('i64.load32_u', 2),
    ('i32.store', 2), ('i64.store', 3), ('f32.store', 2), ('f64.store', 3),
    ('i32.store8', 0), ('i32.store16', 1), ('i64.store8', 0), ('i64.store16', 1),
    ('i64.store32', 2),
)):
    OP[name] = bytes([0x28 + i])
    _MEMORY_ALIGNMENTS[name] = alignment
# {name: opcode plus alignment byte, by alignment exponent}.
_MEMORY_PREFIXES = {name: tuple(OP[name] + _ONE_BYTE[exponent] for exponent in range(alignment + 1))
                    for name, alignment in _MEMORY_ALIGNMENTS.items()}
OP['memory.copy'] = b'\xfc\x0a'
OP['memory.fill'] = b'\xfc\x0b'


def memory_op(name, alignment=0, offset=0):
    """Encode a load/store plus memarg; alignment is an exponent, not byte size."""
    if name not in _MEMORY_ALIGNMENTS:
        raise ValueError(f'Not a load/store instruction: {name}')
    if type(alignment) is not int or not 0 <= alignment <= _MEMORY_ALIGNMENTS[name]:
        raise ValueError(f'Invalid alignment exponent for {name}: {alignment}')
    if type(offset) is int and 0 <= offset < 128:
        return _MEMORY_PREFIXES[name][alignment] + _ONE_BYTE[offset]
    return _MEMORY_PREFIXES[name][alignment] + _u32(offset)


def memory_copy():
    """Stack operands: destination, source, byte count; overlap is supported."""
    return OP['memory.copy'] + b'\x00\x00'


def memory_init(segment):
    """Stack operands: destination, offset in the passive segment, byte count."""
    return b'\xfc\x08' + _u32(segment) + b'\x00'


def memory_fill():
    """Stack operands: destination, byte value, byte count."""
    return OP['memory.fill'] + b'\x00'


def _indexed(name):
    """The instruction with each one-byte index, for the encoders below."""
    return tuple(OP[name] + index for index in _ONE_BYTE)


_GLOBAL_GET, _GLOBAL_SET = _indexed('global.get'), _indexed('global.set')
_LOCAL_GET, _LOCAL_SET, _LOCAL_TEE = _indexed('local.get'), _indexed('local.set'), _indexed('local.tee')
_CALL = _indexed('call')
# i32.const and i64.const of -64..63, by the low seven bits of the value.
_SMALL_CONST = {'i32': _indexed('i32.const'), 'i64': _indexed('i64.const')}


def global_get(index):
    if type(index) is int and 0 <= index < 128:
        return _GLOBAL_GET[index]
    return OP['global.get'] + _u32(index)


def global_set(index):
    if type(index) is int and 0 <= index < 128:
        return _GLOBAL_SET[index]
    return OP['global.set'] + _u32(index)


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
    if type(index) is int and 0 <= index < 128:
        return _LOCAL_GET[index]
    return OP['local.get'] + _u32(index)


def local_set(index):
    if type(index) is int and 0 <= index < 128:
        return _LOCAL_SET[index]
    return OP['local.set'] + _u32(index)


def local_tee(index):
    if type(index) is int and 0 <= index < 128:
        return _LOCAL_TEE[index]
    return OP['local.tee'] + _u32(index)


def call_indirect(type_index):
    return b'\x11' + uleb(type_index) + b'\x00'


def call(index):
    if type(index) is int and 0 <= index < 128:
        return _CALL[index]
    return OP['call'] + _u32(index)


def const(value, wasm_type):
    """Encode a scalar constant; integers also accept unsigned bit patterns.

    For example const(0xffffffff, 'i32') encodes the same bits as const(-1, 'i32').
    Floats use IEEE little-endian bytes and preserve signed zero.
    """
    if type(value) is int and -64 <= value < 64 and type(wasm_type) is str:
        small = _SMALL_CONST.get(wasm_type)
        if small is not None:
            return small[value & 0x7f]
    _type(wasm_type)
    if wasm_type in {'i32', 'i64'}:
        bits = 32 if wasm_type == 'i32' else 64
        if type(value) is not int or not -(1 << (bits - 1)) <= value < 1 << bits:
            raise ValueError(f'Constant is outside {wasm_type} signed/unsigned range')
        if value >= 1 << (bits - 1):
            value -= 1 << bits
        payload = _signed(value)
    else:
        if type(value) not in (int, float):
            raise ValueError('Floating constant requires a number')
        try:
            payload = struct.pack('<f' if wasm_type == 'f32' else '<d', value)
        except (OverflowError, struct.error) as error:
            raise ValueError(f'Constant cannot be represented as {wasm_type}') from error
    return OP[wasm_type + '.const'] + payload


# The high half of the i64 constant that marks a source line in a debug
# build (DirectWasmBackend.line_mark): the constant and a drop. Marks go
# through inlining and the rewrites with the code and are taken out before a
# body is defined, so a pass that looks at neighbouring instructions must
# look past them, and none may count them as code.
LINE_MARK = 0x43524B4C << 32
# Reserve the top bit of the marker ID for storage transitions.
LOCATION_MARK_BIT = 1 << 31
LINE_MARK_BYTES = len(const(LINE_MARK, 'i64')) + 1
LINE_MARK_TAIL = const(LINE_MARK, 'i64')[6:] + OP['drop']


def is_line_mark(constant, following):
    """Whether two consecutive instructions, as their bytes, are a line mark."""
    return following == OP['drop'] and constant[:1] == b'\x42' and constant[6:] == LINE_MARK_TAIL[:-1]


def unmarked_size(code):
    """The size of code without its line marks."""
    return len(code) - LINE_MARK_BYTES * code.count(LINE_MARK_TAIL)


def _vector(items):
    return _u32(len(items)) + b''.join(items)


def _section(identifier, payload):
    return bytes([identifier]) + _u32(len(payload)) + payload


class Module:
    """Declare imports first, then function signatures; define bodies in any order.

    import_function(module, name, params, result) returns a unified function index.
    No function imports may be added after the first declare_function(), even before its
    body is defined. Imported functions can be called/exported but not defined.

    add_data(offset, data) appends an active memory-0 segment. Data may be added
    before memory declaration. encode() requires all segments (including empty
    ones) to fit declared INITIAL memory, without address wraparound. Overlaps
    are legal and initialize in insertion order.

    set_passive_data(data) adds one passive segment after the active ones, at
    passive_segment(); only memory.init reads it, so it takes no memory.
    """
    def __init__(self):
        self.uses_simd128 = False
        self._signatures = []
        self._signature_indices = {}
        self._functions = []
        self._imports = []
        self._bodies = {}
        self._exports = {}
        self._memory = None
        self._shared_import = False
        self._min_pages = None
        self._data = []
        self._passive = None
        self._globals = []
        # Function indices reachable through call_indirect; slot i is table[i].
        self._table = []
        # Functions whose nonzero i32 result reports a failure: an if that
        # tests a call to one of them right away is hinted as not taken.
        self.failure_status_functions = frozenset()
        # Pruning precedes the choice of status functions. Keep the
        # renumbered call/if pairs alongside their exact immutable body.
        self._hint_sites = {}
        # Debug data, all keyed by function index: names, local names and
        # the source place of each declaration. None of it is in a module
        # until set_debug_data() is called, so a release module names no source.
        self._function_names = {}
        self._local_names = {}
        self._places = {}
        # {function: [(offset in its body, file, line)]}, from define_function().
        self._lines = {}
        self.emit_empty_lines = False

    def set_debug_data(self, function_names, local_names=None, places=None):
        """Names for the "name" section and places for "crank.places".

        function_names is {function: name}, local_names {function: {local: name}}
        and places {function: "file:line:col"}. encode() writes "name" as the
        standard custom section engines and tools read, and "crank.places" as
        a vector of (function index, text) in index order."""
        for index in (*function_names, *(local_names or {}), *(places or {})):
            self._index(index)
        self._function_names = dict(function_names)
        self._local_names = {index: dict(names) for index, names in (local_names or {}).items() if names}
        self._places = dict(places or {})

    def _debug_sections(self, starts):
        """starts is {function: offset of its body in the module}."""
        def text(value):
            raw = value.encode('utf-8', 'replace')
            return _u32(len(raw)) + raw
        def custom(name, payload):
            return _section(0, text(name) + payload)
        def name_map(names):
            return _vector([_u32(index) + text(names[index]) for index in sorted(names)])
        data = b''
        if self._places:
            data += custom('crank.places', name_map(self._places))
        if self._lines or self.emit_empty_lines:
            # Engines report a trap as an offset in the module. Each entry is
            # (offset minus the previous one, file + 1, line), in offset order;
            # the start of every body is an entry with file 0, "no line", so a
            # function without lines does not take those of the one before.
            files, entries = {}, {}
            for index in sorted(starts):
                entries[starts[index]] = (0, 0)
                for offset, file, line in self._lines.get(index, ()):
                    entries[starts[index] + offset] = (files.setdefault(file, len(files)) + 1, line)
            rows, previous = [], 0
            for offset in sorted(entries):
                file, line = entries[offset]
                rows.append(_u32(offset - previous) + _u32(file) + _u32(line))
                previous = offset
            data += custom('crank.lines', _vector([text(file) for file in files]) + _vector(rows))
        payload = b''
        if self._function_names:
            body = name_map(self._function_names)
            payload += b'\x01' + _u32(len(body)) + body
        if self._local_names:
            body = _vector([_u32(index) + name_map(self._local_names[index]) for index in sorted(self._local_names)])
            payload += b'\x02' + _u32(len(body)) + body
        if payload:
            # The name section comes after the data section.
            data += custom('name', payload)
        return data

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
            self._exports[export] = (0, index)
        return index

    def import_function(self, module: str, name: str, params: tuple[str, ...],
                        result: str | None) -> int:
        """Declare a function import before any defined-function declarations."""
        if len(self._functions) != len(self._imports):
            raise ValueError('Function imports must precede defined function declarations')
        names = []
        for value in (module, name):
            if not isinstance(value, str):
                raise ValueError('Import module/name must be strings')
            try:
                raw = value.encode('utf-8')
            except UnicodeEncodeError as error:
                raise ValueError('Import module/name must be valid UTF-8') from error
            names.append(_u32(len(raw)) + raw)
        # Reuse declaration validation/signature deduplication. No state changes
        # occur until both names and the signature have passed validation.
        index = self.declare_function(params, result)
        self._imports.append(b''.join(names) + b'\x00' + _u32(self._functions[index]))
        return index

    def signature_index(self, params: tuple[str, ...], result: str | None) -> int:
        """The type index call_indirect checks a function value against."""
        signature = (tuple(params), result)
        if signature not in self._signature_indices:
            self._signature_indices[signature] = len(self._signatures)
            self._signatures.append(signature)
        return self._signature_indices[signature]

    def table_slot(self, index: int) -> int:
        """The table-0 slot holding function index; added on first use only."""
        self._index(index)
        if index not in self._table:
            self._table.append(index)
        return self._table.index(index)

    def table_functions(self) -> tuple[int, ...]:
        return tuple(self._table)

    def add_data(self, offset: int, data: bytes) -> None:
        """Append active data for memory 0; enforce initial-memory bounds at encode."""
        _u32(offset)
        if not isinstance(data, bytes):
            raise ValueError('Data segment contents must be bytes')
        _u32(len(data))
        self._data.append((offset, data))

    def set_passive_data(self, data: bytes) -> None:
        self._passive = data

    def passive_segment(self) -> int:
        """Index of the passive segment; every active segment must be added by now."""
        return len(self._data)

    def function_arity(self, index: int) -> tuple[int, int]:
        """(values a call to the function pops, values it pushes)."""
        params, result = self._signatures[self._functions[self._index(index) or index]]
        return len(params), int(result is not None)

    def define_function(self, index: int, locals: tuple[str, ...], code: bytes, lines=()):
        """lines is [(offset in code, file, line)]: the source line of the
        statement whose code starts at each offset, for "crank.lines"."""
        self._index(index)
        if index < len(self._imports):
            raise ValueError(f'Cannot define imported function {index}')
        if index in self._bodies:
            raise ValueError(f'Function {index} is already defined')
        locals = tuple(locals)
        for ty in locals:
            if ty != "v128":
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
        declarations = _vector([_u32(count) + (b"\x7b" if ty == "v128" else _type(ty))
                                for count, ty in groups])
        self._bodies[index] = declarations + code + OP['end']
        if lines:
            self._lines[index] = [(len(declarations) + offset, file, line) for offset, file, line in lines]

    def _pruning_parts(self, index, body, position):
        """Return (opcode, immediate, raw) parts for call and line remapping."""
        from crank_lang.backends.direct_wasm.wasm_code import _structure
        return _structure(body[position:-1])

    def remove_functions(self, dead) -> dict[int, int]:
        """Cleanup defined functions no remaining code calls; return {old: new} for the rest.

        Calls and exports are renumbered. Raises if a kept function or an
        export still refers to a dropped one."""
        from crank_lang.backends.direct_wasm.wasm_code import CALL, IF
        dead = set(dead)
        for index in dead:
            self._index(index)
            if index < len(self._imports) or index not in self._bodies:
                raise ValueError(f'Cannot remove function {index}')
        if not dead:
            return {index: index for index in range(len(self._functions))}
        mapping, kept, lines = {}, [], {}
        for index, signature in enumerate(self._functions):
            if index not in dead:
                mapping[index] = len(kept)
                kept.append(signature)
        for name, (kind, index) in self._exports.items():
            if kind == 0:
                if index in dead:
                    raise ValueError(f'Export {name!r} refers to removed function {index}')
                self._exports[name] = (0, mapping[index])
        if any(index in dead for index in self._table):
            raise ValueError('A table slot refers to a removed function')
        self._table = [mapping[index] for index in self._table]
        bodies, hint_sites = {}, {}
        for index, body in self._bodies.items():
            if index in dead:
                continue
            position = _code_start(body)
            parts, sites = [body[:position]], []
            # A renumbered call may change size, which moves the lines after it.
            starts, moved, old, new = {}, [], position, position
            for offset, file, line in self._lines.get(index, ()):
                starts.setdefault(offset, []).append((file, line))
            for op, immediate, raw in self._pruning_parts(index, body, position):
                if old in starts:
                    moved.extend((new, file, line) for file, line in starts[old])
                old += len(raw)
                if op == CALL:
                    if immediate in dead:
                        raise ValueError(f'Function {index} calls removed function {immediate}')
                    target = mapping[immediate]
                    raw = call(target)
                    # old is now the next opcode or the final function end.
                    # Its new offset includes the remapped call's LEB width.
                    if body[old] == IF:
                        sites.append((target, new + len(raw)))
                parts.append(raw)
                new += len(raw)
            slot = mapping[index]
            bodies[slot] = b''.join(parts) + OP['end']
            hint_sites[slot] = bodies[slot], tuple(sites)
            if moved:
                lines[slot] = moved
        self._functions, self._bodies, self._lines = kept, bodies, lines
        self._hint_sites = hint_sites
        for attribute in ('_function_names', '_local_names', '_places'):
            setattr(self, attribute, {mapping[index]: value for index, value in getattr(self, attribute).items()
                                      if index in mapping})
        return mapping

    def export_function(self, name: str, index: int):
        self._index(index)
        self._export_name(name)
        self._exports[name] = (0, index)

    def declare_memory(self, min_pages, max_pages=None, export=None, *, experimental_shared_import=False) -> int:
        """Declare one memory32 (64 KiB pages).

        The private W3 experiment imports a bounded shared env.memory. Its
        host owns initialization and must provide disjoint worker stacks.
        Ordinary Crank programs still use instance-local memory.
        """
        if type(experimental_shared_import) is not bool:
            raise ValueError('experimental_shared_import must be a bool')
        if experimental_shared_import and max_pages is None:
            raise ValueError('Shared memory requires a maximum')
        if self._memory is not None:
            raise ValueError('Only one memory is supported')
        for pages in (min_pages,) if max_pages is None else (min_pages, max_pages):
            if type(pages) is not int or not 0 <= pages <= 65536:
                raise ValueError('Memory32 limits must be between 0 and 65536 pages')
        if max_pages is not None and max_pages < min_pages:
            raise ValueError('Memory maximum must be at least its minimum')
        if export is not None:
            self._export_name(export)
        self._shared_import = experimental_shared_import
        if max_pages is None:
            self._memory = b'\x00' + _u32(min_pages)
        else:
            flags = b'\x03' if self._shared_import else b'\x01'
            self._memory = flags + _u32(min_pages) + _u32(max_pages)
        self._min_pages = min_pages
        if export is not None:
            self._exports[export] = (2, 0)
        return 0

    def declare_global(self, wasm_type, initial, mutable=True, export=None) -> int:
        """Declare a scalar global initialized by a typed constant (not raw code)."""
        value_type = _type(wasm_type)
        if type(mutable) is not bool:
            raise ValueError('Global mutability must be bool')
        initializer = const(initial, wasm_type) + OP['end']
        if export is not None:
            self._export_name(export)
        index = len(self._globals)
        _u32(index)
        self._globals.append(value_type + bytes([int(mutable)]) + initializer)
        if export is not None:
            self._exports[export] = (3, index)
        return index

    @staticmethod
    def _walk_hint_sites(body):
        """Find call/if pairs for a body that has no pruning record."""
        from crank_lang.backends.direct_wasm.wasm_code import CALL, IF, _structure
        position = _code_start(body)
        previous = None
        for op, immediate, raw in _structure(body[position:-1]):
            if op == IF and previous is not None:
                yield previous, position
            previous = immediate if op == CALL else None
            position += len(raw)

    def _branch_hints(self, first_defined):
        """Hint every if fed straight by a failure-status call as unlikely.

        Offsets count from the start of the function body, its local
        declarations included; a hint is (offset, size 1, value 0)."""
        if not self.failure_status_functions:
            return []
        result = []
        for index in range(first_defined, len(self._functions)):
            body = self._bodies[index]
            record = self._hint_sites.get(index)
            sites = record[1] if record is not None and record[0] is body else self._walk_hint_sites(body)
            hints = [_u32(offset) + b'\x01\x00' for callee, offset in sites
                     if callee in self.failure_status_functions]
            if hints:
                result.append(_u32(index) + _vector(hints))
        return result

    def encode(self) -> bytes:
        first_defined = len(self._imports)
        missing = [i for i in range(first_defined, len(self._functions)) if i not in self._bodies]
        if missing:
            raise ValueError(f'Undefined function bodies: {missing}')
        if self._data and self._shared_import:
            # Every new worker would reinitialize live shared bytes.
            raise ValueError('Shared memory cannot use active data segments')
        if self._data and self._memory is None:
            raise ValueError('Active data segments require declared memory 0')
        for offset, contents in self._data:
            if offset + len(contents) > self._min_pages * 65536:
                raise ValueError('Data segment exceeds declared initial memory')
        data = b'\x00asm\x01\x00\x00\x00'
        if self._signatures:
            signatures = [b'\x60' + _vector([_type(t) for t in params])
                          + _vector([] if result is None else [_type(result)])
                          for params, result in self._signatures]
            data += _section(1, _vector(signatures))
        imports = self._imports
        if self._shared_import:
            # Memory 0 has a separate index space. Keep function indices and
            # the declaration list unchanged, including on repeated encode().
            imports = [*imports, b'\x03env\x06memory\x02' + self._memory]
        if imports:
            data += _section(2, _vector(imports))
        if len(self._functions) > first_defined:
            data += _section(3, _vector([_u32(i) for i in self._functions[first_defined:]]))
        if self._table:
            # One funcref table sized exactly to its segment: no growth, no null slot.
            data += _section(4, _vector([b'\x70\x01' + _u32(len(self._table)) + _u32(len(self._table))]))
        if self._memory is not None and not self._shared_import:
            data += _section(5, _vector([self._memory]))
        if self._globals:
            data += _section(6, _vector(self._globals))
        if self._exports:
            exports = []
            for name, (kind, index) in self._exports.items():
                raw = name.encode('utf-8')
                exports.append(_u32(len(raw)) + raw + bytes([kind]) + _u32(index))
            data += _section(7, _vector(exports))
        if self._table:
            data += _section(9, _vector([b'\x00' + const(0, 'i32') + OP['end'] + _vector([_u32(i) for i in self._table])]))
        hints = self._branch_hints(first_defined)
        if hints:
            # Branch hints must precede the code section they describe.
            name = b'metadata.code.branch_hint'
            data += _section(0, _u32(len(name)) + name + _vector(hints))
        if self._passive is not None:
            # memory.init needs the segment count before the code section.
            data += _section(12, _u32(len(self._data) + 1))
        starts = {}
        if len(self._functions) > first_defined:
            bodies = [self._bodies[i] for i in range(first_defined, len(self._functions))]
            payload = _vector([_u32(len(body)) + body for body in bodies])
            at = len(data) + 1 + len(_u32(len(payload))) + len(_u32(len(bodies)))
            for index, body in enumerate(bodies, first_defined):
                at += len(_u32(len(body)))
                starts[index] = at
                at += len(body)
            data += _section(10, payload)
        if self._data or self._passive is not None:
            segments = [b'\x00' + const(offset, 'i32') + OP['end']
                        + _u32(len(contents)) + contents for offset, contents in self._data]
            if self._passive is not None:
                segments.append(b'\x01' + _u32(len(self._passive)) + self._passive)
            data += _section(11, _vector(segments))
        data += self._debug_sections(starts)
        if self.uses_simd128 or self._shared_import:
            # LLVM expects target_features after the name section, including
            # when debug builds carry source locations and function names.
            name = b'target_features'
            required = []
            if self._shared_import:
                required.append(b'atomics')
            if self.uses_simd128:
                required.append(b'simd128')
            features = [b'+' + _u32(len(feature)) + feature for feature in required]
            data += _section(0, _u32(len(name)) + name + _vector(features))
        return data
