"""Executed Wasm instruction counts per function and opcode class.

instrument() rewrites a module so every basic block bumps its own exported
i64 global; run() executes one export under Node and multiplies each block's
execution count by its static opcode histogram. per_iteration() subtracts two
round counts, so setup and teardown cancel. Timing is not measured.

Counting rules, identical for every module so two compilers can be compared:
- A block starts at function entry, after loop/if/else/end and after br_if.
  Code after br, br_table, return or unreachable is dead until the next
  else/end and is never counted.
- Calls and trap guards do not end a block, so counts are exact only for
  executions that do not trap.
- else and end are structure, not instructions, and are not counted.
- A trap guard is "if unreachable end": the if is counted as trap_guard and
  its body, which never completes, is not counted.
- When a function starts by reading the stack-pointer global, everything up to
  and including the first write of that global is frame_setup, including its
  overflow guards. Later stack-pointer accesses are sp_get and sp_set.
- Every memory.copy adds its dynamic byte count to copy_bytes, and every
  memory.fill adds its dynamic byte count to fill_bytes.
- total counts every instruction as 1. op_weight is the extra cost of the few
  instructions in OP_WEIGHTS, so total + op_weight is the weighted count.
run_main() runs uni_run (the program's main) once with given stdin and
count() totals that whole run, start-up included, with the interface of
native_instruction_profile.count(): programs that read input or print, and
host start-up costs, which no round-count export can measure.
    python3 tools/profiling/wasm_instruction_profile.py PROGRAM --main [--input FILE] [--engine E] [--json]
v8_summary() runs the unmodified module under default tiering and reports
which functions reached TurboFan and what --trace-wasm-inlining decided.
The default simd-v2 schedule prices emitted SIMD128 instructions. Select
--simd-model simd-v1 to reproduce the original 74 prices, or
--simd-model scalar for the historical scalar-only measurement.
Unknown opcodes (including GC and exceptions) and unpriced SIMD instructions
raise instead of being guessed.
"""
import argparse
import base64
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from fractions import Fraction
from pathlib import Path
from types import MappingProxyType

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
try:
    from crank_lang.backends.shared.wasm_binary import sleb, uleb
except ModuleNotFoundError:  # bench_changed.py also runs this file against trees from before the move
    from crank_lang.backends.direct_wasm.wasm_binary import sleb, uleb

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / 'tools/profiling/wasm_instruction_profile.mjs'
NODE_FLAGS = ('--no-wasm-lazy-compilation',)
CLASSES = ('memory_copy', 'memory_fill', 'load', 'store', 'frame_setup', 'sp_get', 'sp_set', 'global',
           'local', 'const', 'call', 'trap_guard', 'control', 'compare', 'arithmetic',
           'conversion', 'other')
# Relative cost of the instructions that are far dearer than the rest, in units
# of one simple instruction (an add, a load, a predicted branch: about one
# cycle). Rough x86-64 latencies from Agner Fog's instruction tables
# (https://www.agner.org/optimize/instruction_tables.pdf) and https://uops.info:
# 64-bit DIV/IDIV roughly 15-40 cycles on recent cores and far more on older
# ones, 32-bit roughly 10-26, DIVSD/SQRTSD roughly 13-20, DIVSS/SQRTSS roughly
# 11-12. call_indirect adds a bounds check, a signature check and an indirect
# branch to a call. memory.grow leaves the guest for the engine and may map or
# move memory. The values are deliberately round and fixed: they rank a
# division far above an add without modelling one processor, and changing them
# moves every executed cost. Every SIMD instruction requires an explicit entry
# before it can be counted, including those with weight 1.
OP_WEIGHTS = {
    **dict.fromkeys((0x6d, 0x6e, 0x6f, 0x70), 12),  # i32.div_s, div_u, rem_s, rem_u
    **dict.fromkeys((0x7f, 0x80, 0x81, 0x82), 20),  # i64.div_s, div_u, rem_s, rem_u
    0x91: 6, 0x95: 6,                               # f32.sqrt, f32.div
    0x9f: 8, 0xa3: 8,                               # f64.sqrt, f64.div
    0x11: 4,                                        # call_indirect
    0x40: 100,                                      # memory.grow
}
# Versioned models for standard SIMD128. Keep these tables self-contained because
# the benchmark harness loads this file against earlier compiler trees.
# A new schedule requires a new identifier. Scalar weights are unchanged.
SIMD_MODEL = 'simd-v1'
SIMD_WEIGHTS = MappingProxyType({
    **dict.fromkeys((
        0x00, 0x07, 0x08, 0x09, 0x0a, 0x0b, 0x0c, 0x0d,  # memory, constant, shuffle
        0x0f, 0x10, 0x11, 0x12, 0x13, 0x14,              # splats
        0x15, 0x16, 0x17, 0x18, 0x19, 0x1a, 0x1b, 0x1c,  # lane operations
        0x1d, 0x1e, 0x1f, 0x20, 0x21, 0x22,
        0x23, 0x24, 0x2d, 0x2e, 0x37, 0x38, 0x41, 0x42,  # comparisons, any_true
        0x47, 0x48, 0x53, 0xd6, 0xd7,
        0x6e, 0x71, 0x8e, 0x91, 0x95, 0x9e, 0x9f, 0xa9,  # integer arithmetic, extensions
        0xae, 0xb1, 0xb5, 0xc9, 0xce, 0xd1, 0xd5,
        0xe0, 0xe4, 0xe5, 0xe6, 0xe8, 0xe9, 0xea,        # f32x4 abs, add/sub/mul, min/max/pmin
        0xec, 0xf0, 0xf1, 0xf2, 0xf4, 0xf5, 0xf6,        # f64x2 counterparts
    ), 1),
    0xe3: 24, 0xe7: 24,  # f32x4.sqrt, div at 4 * 6
    0xef: 16, 0xf3: 16,  # f64x2.sqrt, div at 2 * 8
})
DEFAULT_SIMD_MODEL = 'simd-v2'
SIMD_V2_WEIGHTS = MappingProxyType({
    **SIMD_WEIGHTS,
    **dict.fromkeys((
        0x25, 0x26, 0x29, 0x2a,  # i8x16 signed and unsigned lt/le
        0x2f, 0x30, 0x33, 0x34,  # i16x8 signed and unsigned lt/le
        0x39, 0x3a, 0x3d, 0x3e,  # i32x4 signed and unsigned lt/le
        0xd8, 0xda,              # i64x2 signed lt/le
        0x43, 0x45, 0x49, 0x4b,  # f32x4 and f64x2 lt/le
        0x6f, 0x70, 0x72, 0x73, 0x8f, 0x90, 0x92, 0x93,  # saturating add/sub
        0x64, 0x84, 0xa4, 0xc4,  # integer bitmask
        0x4e, 0x50, 0x51, 0x52,  # v128.and, or, xor, bitselect
    ), 1),
})
_SIMD_MODELS = MappingProxyType({
    SIMD_MODEL: SIMD_WEIGHTS,
    DEFAULT_SIMD_MODEL: SIMD_V2_WEIGHTS,
})
COUNTER_PREFIX = '__profile_block_'
BYTES_PREFIX = '__profile_copy_bytes_'
FILL_PREFIX = '__profile_fill_bytes_'


class Reader:
    def __init__(self, data, position=0, end=None):
        self.data, self.position = data, position
        self.end = len(data) if end is None else end

    def byte(self):
        if self.position >= self.end:
            raise ValueError('Truncated Wasm module')
        self.position += 1
        return self.data[self.position - 1]

    def take(self, count):
        if count < 0 or self.position + count > self.end:
            raise ValueError('Truncated Wasm module')
        self.position += count
        return self.data[self.position - count:self.position]

    def leb(self):
        """Skip one LEB128 of either signedness and return its unsigned reading."""
        value = shift = 0
        while True:
            byte = self.byte()
            value |= (byte & 0x7f) << shift
            shift += 7
            if not byte & 0x80:
                return value
            if shift > 70:
                raise ValueError('Overlong LEB128')

    def name(self):
        return self.take(self.leb()).decode('utf-8')


def sections(binary):
    if binary[:8] != b'\x00asm\x01\x00\x00\x00':
        raise ValueError('Not a WebAssembly 1.0 binary module')
    reader, result = Reader(binary, 8), []
    while reader.position < reader.end:
        identifier = reader.byte()
        result.append((identifier, reader.take(reader.leb())))
    return result


def _vector_count(payload):
    reader = Reader(payload)
    return reader.leb(), reader


def _imports(payload):
    """Imported function type indices and the imported global count."""
    count, reader = _vector_count(payload)
    functions, globals_ = [], 0
    for _ in range(count):
        reader.name(); reader.name()
        kind = reader.byte()
        if kind == 0:
            functions.append(reader.leb())
        elif kind == 1:
            reader.byte()
            flags = reader.leb(); reader.leb()
            if flags & 1: reader.leb()
        elif kind == 2:
            flags = reader.leb(); reader.leb()
            if flags & 1: reader.leb()
        elif kind == 3:
            reader.byte(); reader.byte(); globals_ += 1
        else:
            raise ValueError(f'Unsupported import kind {kind}')
    return functions, globals_


def _param_counts(payload):
    count, reader = _vector_count(payload)
    result = []
    for _ in range(count):
        if reader.byte() != 0x60:
            raise ValueError('Unsupported non-function type')
        params = reader.leb(); reader.take(params)
        reader.take(reader.leb())
        result.append(params)
    return result


def function_names(binary):
    """Function index to name from the optional custom name section."""
    names = {}
    for identifier, payload in sections(binary):
        if identifier != 0:
            continue
        reader = Reader(payload)
        if reader.name() != 'name':
            continue
        while reader.position < reader.end:
            kind, size = reader.byte(), reader.leb()
            end = reader.position + size
            if kind == 1:
                for _ in range(reader.leb()):
                    index = reader.leb()
                    names[index] = reader.name()
            reader.position = end
    return names


def _blocktype(reader):
    if reader.data[reader.position] in (0x40, 0x7f, 0x7e, 0x7d, 0x7c, 0x7b, 0x70, 0x6f):
        reader.byte()
    else:
        reader.leb()


def _memarg(reader):
    if reader.leb() & 0x40:
        reader.leb()
    reader.leb()


# The gate loads this profiler against both measured compiler trees. Keep SIMD
# decoding here so the base compiler need not provide a new module.
# Instruction encodings and immediate operands:
# https://webassembly.github.io/spec/core/binary/instructions.html#vector-instructions
_SIMD_RESERVED = frozenset((0x9a, 0xa2, 0xa5, 0xa6, 0xaf, 0xb0, 0xb2, 0xb3,
                            0xb4, 0xbb, 0xc2, 0xc5, 0xc6, 0xcf, 0xd0, 0xd2,
                            0xd3, 0xd4, 0xe2, 0xee))
_SIMD_MEMORY_ALIGNMENT = dict(enumerate((4, 3, 3, 3, 3, 3, 3, 0, 1, 2, 3, 4)))
_SIMD_MEMORY_ALIGNMENT.update(enumerate((0, 1, 2, 3, 0, 1, 2, 3, 2, 3), 0x54))
_SIMD_LANE_COUNTS = dict(enumerate((16, 16, 16, 8, 8, 8, 4, 4, 2, 2, 4, 4, 2, 2), 0x15))
_SIMD_LANE_COUNTS.update(enumerate((16, 8, 4, 2, 16, 8, 4, 2), 0x54))


def _unsigned_leb(reader, bits):
    value = 0
    for shift in range(0, bits, 7):
        byte = reader.byte()
        value |= (byte & 0x7f) << shift
        if not byte & 0x80:
            if value >= 1 << bits:
                raise ValueError(f'Unsigned LEB128 exceeds {bits} bits in SIMD instruction')
            return value
    raise ValueError(f'Overlong {bits}-bit LEB128 in SIMD instruction')


def _simd_memarg(reader, subopcode):
    flags = _unsigned_leb(reader, 32)
    alignment = flags & 0x3f
    if flags & ~0x7f or alignment > _SIMD_MEMORY_ALIGNMENT[subopcode]:
        raise ValueError(f'Invalid SIMD memory alignment flags {flags:#x}')
    if flags & 0x40:
        _unsigned_leb(reader, 32)  # explicit memory index
    _unsigned_leb(reader, 64)  # the offset is encoded as u64


def decode_simd(reader):
    """Consume a standard SIMD subopcode and immediates after the prefix byte."""
    subopcode = _unsigned_leb(reader, 32)
    if subopcode > 0xff or subopcode in _SIMD_RESERVED:
        raise ValueError(f'Unsupported 0xfd SIMD instruction {subopcode:#x}')
    if subopcode in _SIMD_MEMORY_ALIGNMENT:
        _simd_memarg(reader, subopcode)
    if subopcode == 0x0c:  # v128.const
        reader.take(16)
    elif subopcode == 0x0d:  # i8x16.shuffle
        if any(lane >= 32 for lane in reader.take(16)):
            raise ValueError('SIMD shuffle index outside 0..31')
    elif subopcode in _SIMD_LANE_COUNTS:
        count = _SIMD_LANE_COUNTS[subopcode]
        if reader.byte() >= count:
            raise ValueError(f'SIMD lane index outside 0..{count - 1}')
    return subopcode


def _simd_class(subopcode):
    """Classify a decoded SIMD instruction using the existing count classes."""
    if subopcode <= 0x0a or 0x54 <= subopcode <= 0x57 or subopcode in (0x5c, 0x5d):
        return 'load'
    if subopcode == 0x0b or 0x58 <= subopcode <= 0x5b:
        return 'store'
    if subopcode == 0x0c:
        return 'const'
    if subopcode <= 0x22 or subopcode in (0x64, 0x84, 0xa4, 0xc4):
        return 'other'  # lane movement, splats, shuffles, bitmasks
    if (0x23 <= subopcode <= 0x4c or 0xd6 <= subopcode <= 0xdb
            or subopcode in (0x53, 0x63, 0x83, 0xa3, 0xc3)):
        return 'compare'
    if (subopcode in (0x5e, 0x5f, 0x65, 0x66) or 0x85 <= subopcode <= 0x8a
            or 0xa7 <= subopcode <= 0xaa or 0xc7 <= subopcode <= 0xca or subopcode >= 0xf8):
        return 'conversion'
    return 'arithmetic'


def _instruction(reader, stack_global, weights=None):
    """Consume one instruction; return (class or None, opcode, immediate)."""
    op = reader.byte()
    if op in (0x02, 0x03, 0x04):
        _blocktype(reader); return 'control', op, None
    if op in (0x05, 0x0b):
        return None, op, None
    if op in (0x0c, 0x0d):
        reader.leb(); return 'control', op, None
    if op == 0x0e:
        for _ in range(reader.leb() + 1): reader.leb()
        return 'control', op, None
    if op == 0x0f:
        return 'control', op, None
    if op == 0x10:
        return 'call', op, reader.leb()
    if op == 0x11:
        reader.leb(); reader.leb(); return 'call', op, None
    if op in (0x00, 0x01, 0x1a, 0x1b):
        return 'other', op, None
    if op == 0x1c:
        reader.take(reader.leb()); return 'other', op, None
    if op in (0x20, 0x21, 0x22):
        reader.leb(); return 'local', op, None
    if op in (0x23, 0x24):
        index = reader.leb()
        if index != stack_global: return 'global', op, index
        return ('sp_get' if op == 0x23 else 'sp_set'), op, index
    if 0x28 <= op <= 0x35:
        _memarg(reader); return 'load', op, None
    if 0x36 <= op <= 0x3e:
        _memarg(reader); return 'store', op, None
    if op in (0x3f, 0x40):
        reader.byte(); return 'other', op, None
    if op in (0x41, 0x42):
        reader.leb(); return 'const', op, None
    if op == 0x43:
        reader.take(4); return 'const', op, None
    if op == 0x44:
        reader.take(8); return 'const', op, None
    if 0x45 <= op <= 0x66:
        return 'compare', op, None
    if 0x67 <= op <= 0xa6:
        return 'arithmetic', op, None
    if 0xa7 <= op <= 0xc4:
        return 'conversion', op, None
    if op == 0xfc:
        sub = reader.leb()
        if sub <= 7: return 'conversion', (op, sub), None
        if sub == 10:
            reader.take(2); return 'memory_copy', (op, sub), None
        if sub == 11:
            reader.take(1); return 'memory_fill', (op, sub), None
        if sub == 8:
            # memory.init: data index, memory index. Its bytes are not counted.
            reader.leb(); reader.take(1); return 'other', (op, sub), None
        if sub == 9:
            reader.leb(); return 'other', (op, sub), None
        raise ValueError(f'Unsupported 0xfc instruction {sub}')
    if op == 0xfd:
        sub = decode_simd(reader)
        opcode = (op, sub)
        if opcode not in (OP_WEIGHTS if weights is None else weights):
            raise ValueError(f'Unpriced SIMD instruction 0xfd {sub:#x}')
        return _simd_class(sub), opcode, None
    raise ValueError(f'Unsupported Wasm opcode 0x{op:02x}')


def _bump(index):
    return b'\x23' + uleb(index) + b'\x42\x01\x7c\x24' + uleb(index)


def _instrument_body(body, function, params, first_global, bytes_global, fill_global, stack_global, blocks, weights):
    reader = Reader(body)
    local_count = params
    for _ in range(reader.leb()):
        local_count += reader.leb(); reader.byte()
    declarations_end, scratch = reader.position, local_count
    out, current, depth, copies = bytearray(), None, 0, False

    def start():
        nonlocal current
        current = {'function': function, 'classes': Counter(), 'calls': Counter(), 'op_weight': 0}
        blocks.append(current)
        out.extend(_bump(first_global + len(blocks) - 1))

    start()
    # Open frames remember whether they are a trap guard, whose end keeps the block.
    frames, setup = [], None
    while reader.position < reader.end:
        begin = reader.position
        kind, op, immediate = _instruction(reader, stack_global, weights)
        raw = body[begin:reader.position]
        if setup is None:
            setup = kind == 'sp_get'
        ends_setup = setup and kind == 'sp_set'
        if op in (0x02, 0x03, 0x04):
            guard = op == 0x04 and body[reader.position:reader.position + 2] == b'\x00\x0b'
            frames.append(guard)
            if guard:
                kind = 'trap_guard'
                reader.take(1)
                raw = body[begin:reader.position]
            elif setup:
                setup = False
            if current is not None: current['classes']['frame_setup' if setup else kind] += 1
            out.extend(raw)
            if op != 0x02 and not guard:
                if current is None: current = None
                else: start()
            continue
        if op == 0x05:
            out.extend(raw); start(); continue
        if op == 0x0b:
            if not frames:
                out.extend(raw)
                if reader.position != reader.end: raise ValueError('Code after function end')
                break
            out.extend(raw)
            if not frames.pop(): start()
            continue
        if current is not None:
            current['classes']['frame_setup' if setup else kind] += 1
            current['op_weight'] += weights.get(op, 1) - 1
            if op == 0x10: current['calls'][immediate] += 1
            elif raw[0] == 0xfd:
                # A priced SIMD instruction can also occur inside frame setup.
                # Preserve its identity independently of its reporting class.
                if 'simd' not in current: current['simd'] = Counter()
                current['simd'][op[1]] += 1
        if ends_setup or (setup and op in (0x0c, 0x0d, 0x0e, 0x0f, 0x10, 0x11)):
            setup = False
        if kind in ('memory_copy', 'memory_fill') and current is not None:
            # Both take the byte count last, so tee it and add it to the function's counter.
            copies = True
            target = bytes_global if kind == 'memory_copy' else fill_global
            out.extend(b'\x22' + uleb(scratch) + b'\x23' + uleb(target) + b'\x20' + uleb(scratch)
                       + b'\xad\x7c\x24' + uleb(target))
        out.extend(raw)
        if op == 0x0d and current is not None:
            start()
        elif op in (0x0c, 0x0e, 0x0f, 0x00):
            current = None
    else:
        raise ValueError('Function body has no final end')
    declarations = bytearray(body[:declarations_end])
    if copies:
        reader = Reader(body)
        groups = reader.leb()
        declarations = bytearray(uleb(groups + 1) + body[reader.position:declarations_end] + b'\x01\x7f')
    return bytes(declarations + out)


def _model_tag(simd_model):
    return {} if simd_model is None else {'simd_model': simd_model}


def instrument(binary, stack_global=0, *, simd_model=DEFAULT_SIMD_MODEL):
    """Return (instrumented module, blocks, defined function indices)."""
    weights = OP_WEIGHTS
    if simd_model is not None:
        if simd_model not in _SIMD_MODELS:
            raise ValueError(f'Unknown SIMD cost model {simd_model!r}')
        weights = {**OP_WEIGHTS, **{(0xfd, op): price for op, price in _SIMD_MODELS[simd_model].items()}}
    parts = sections(binary)
    present = {identifier for identifier, _ in parts}
    imported, imported_globals, types, declared = [], 0, [], []
    for identifier, payload in parts:
        if identifier == 1: types = _param_counts(payload)
        elif identifier == 2: imported, imported_globals = _imports(payload)
        elif identifier == 3:
            count, reader = _vector_count(payload)
            declared = [reader.leb() for _ in range(count)]
    globals_payload = next((payload for identifier, payload in parts if identifier == 6), b'\x00')
    existing, reader = _vector_count(globals_payload)
    existing_globals = globals_payload[reader.position:]
    first_global = imported_globals + existing
    bytes_globals = first_global
    fill_globals = first_global + len(declared)
    first_block = first_global + 2 * len(declared)
    blocks, bodies = [], []
    code = next((payload for identifier, payload in parts if identifier == 10), b'\x00')
    count, reader = _vector_count(code)
    if count != len(declared): raise ValueError('Function and code sections disagree')
    for offset in range(count):
        body = reader.take(reader.leb())
        function = len(imported) + offset
        rewritten = _instrument_body(body, function, types[declared[offset]], first_block,
                                     bytes_globals + offset, fill_globals + offset, stack_global, blocks, weights)
        bodies.append(uleb(len(rewritten)) + rewritten)
    added = 2 * len(declared) + len(blocks)
    new_globals = uleb(existing + added) + existing_globals + b'\x7e\x01\x42\x00\x0b' * added
    names = [BYTES_PREFIX + str(len(imported) + i) for i in range(len(declared))]
    names += [FILL_PREFIX + str(len(imported) + i) for i in range(len(declared))]
    names += [COUNTER_PREFIX + str(i) for i in range(len(blocks))]
    entries = b''.join(uleb(len(name)) + name.encode() + b'\x03' + uleb(first_global + i)
                       for i, name in enumerate(names))
    exports_payload = next((payload for identifier, payload in parts if identifier == 7), b'\x00')
    exported, reader = _vector_count(exports_payload)
    new_exports = uleb(exported + len(names)) + exports_payload[reader.position:] + entries
    replacement = {6: new_globals, 7: new_exports, 10: uleb(count) + b''.join(bodies)}
    out, emitted = bytearray(binary[:8]), set()

    def emit(identifier, payload):
        out.extend(bytes([identifier]) + uleb(len(payload)) + payload)
        emitted.add(identifier)

    for identifier, payload in parts:
        if identifier == 0:
            continue
        # Sections are ordered by id; create the global or export section in place.
        for missing in (6, 7):
            if missing not in present and missing not in emitted and identifier > missing:
                emit(missing, replacement[missing])
        emit(identifier, replacement.get(identifier, payload))
    return bytes(out), blocks, [len(imported) + i for i in range(len(declared))]


def run(binary, symbol, rounds, *, stack_global=0, node=None, names=None, simd_model=DEFAULT_SIMD_MODEL):
    """Execute symbol(rounds...) on one instance; return one profile per call."""
    node = node or shutil.which('node')
    if not node: raise RuntimeError('Node.js is required')
    module, blocks, functions = instrument(binary, stack_global, simd_model=simd_model)
    names = {**function_names(binary), **(names or {})}
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / 'instrumented.wasm'
        path.write_bytes(module)
        done = subprocess.run([node, *NODE_FLAGS, str(RUNNER), str(path), symbol, str(len(blocks)),
                               ','.join(map(str, functions)), *map(str, rounds)],
                              capture_output=True, text=True, timeout=600)
    if done.returncode:
        raise RuntimeError('Instruction profile run failed: ' + done.stderr)
    return [{**_model_tag(simd_model), 'rounds': record['rounds'], 'value': record['value'],
             'functions': _per_function(blocks, functions, record, names)}
            for record in json.loads(done.stdout)]


def _per_function(blocks, functions, record, names):
    """Block execution counts of one record -> {function: counters}."""
    per_function = {}
    def entry(function):
        return per_function.setdefault(function, {'name': names.get(function, f'func[{function}]'),
            'entries': 0, 'copy_bytes': 0, 'fill_bytes': 0, 'op_weight': 0, 'classes': Counter(), 'callees': Counter()})
    opened = set()
    for block, executed in zip(blocks, map(int, record['blocks'])):
        item = entry(block['function'])
        if block['function'] not in opened:
            opened.add(block['function']); item['entries'] = executed
        item['op_weight'] += block['op_weight'] * executed
        if 'simd' in block and executed:
            if 'simd' not in item: item['simd'] = Counter()
            for op, count in block['simd'].items(): item['simd'][op] += count * executed
        for name, count in block['classes'].items(): item['classes'][name] += count * executed
        for callee, count in block['calls'].items(): item['callees'][callee] += count * executed
    for function, copied in zip(functions, map(int, record['copy_bytes'])):
        entry(function)['copy_bytes'] = copied
    for function, filled in zip(functions, map(int, record['fill_bytes'])):
        entry(function)['fill_bytes'] = filled
    return per_function


def run_main(binary, data=b'', *, stack_global=0, node=None, names=None, runtime=None, timeout=600, args=(), files=(),
             capture_effects=False, simd_model=DEFAULT_SIMD_MODEL):
    """Execute uni_run once with DATA on stdin: {'status', 'stdout', 'consumed', 'functions'}.

    With args or files, (name, bytes) pairs, the program gets the arguments and
    runs in a new folder that holds the files. capture_effects also returns
    guest stderr and SHA-256 digests of the final flat working directory.

    runtime is the wasm-runtime.mjs that hosts the module (default: this
    checkout's), so a caller can measure another tree's host glue.
    """
    node = node or shutil.which('node')
    if not node: raise RuntimeError('Node.js is required')
    module, blocks, functions = instrument(binary, stack_global, simd_model=simd_model)
    names = {**function_names(binary), **(names or {})}
    with tempfile.TemporaryDirectory() as directory:
        path, stdin = Path(directory) / 'instrumented.wasm', Path(directory) / 'input'
        path.write_bytes(module)
        stdin.write_bytes(data)
        hosted, folder = [], None
        if args or files or capture_effects:
            hosted, folder = ['--args', *map(str, args)], Path(directory) / 'folder'
            folder.mkdir()
            for name, content in files: (folder / name).write_bytes(content)
        done = subprocess.run([node, *NODE_FLAGS, str(RUNNER), '--main', str(runtime or ROOT / 'runtime/js/wasm-runtime.mjs'),
                               str(path), str(stdin), str(len(blocks)), ','.join(map(str, functions)), *hosted],
                              cwd=folder, capture_output=True, text=True, timeout=timeout)
        if done.returncode:
            raise RuntimeError('Instruction profile run failed: ' + done.stderr)
        record = json.loads(done.stdout)
        effects = {}
        if capture_effects:
            effects['stderr'] = base64.b64decode(record['stderr'], validate=True)
            effects['final_files'] = {file.name: hashlib.sha256(file.read_bytes()).hexdigest()
                                      for file in folder.iterdir()}
    return {**_model_tag(simd_model), **effects, 'status': record['status'],
            'stdout': base64.b64decode(record['stdout'], validate=True), 'consumed': record['consumed'],
            'functions': _per_function(blocks, functions, record, names)}


def whole_run(profile):
    """Rows of one run_main() profile in per_iteration()'s shape, counting the whole run."""
    result = {}
    for function, item in profile['functions'].items():
        row = {name: Fraction(item['classes'][name]) for name in CLASSES}
        row['total'] = sum(row.values())
        for key in ('op_weight', 'entries', 'copy_bytes', 'fill_bytes'):
            row[key] = Fraction(item[key])
        if any(row.values()): result[function] = {'name': item['name'], **row}
    return result


def per_iteration(low, high):
    """Exact per-round difference of two profiles from run()."""
    if low.get('simd_model') != high.get('simd_model'):
        raise ValueError('Cannot compare profiles with different SIMD cost models')
    span = high['rounds'] - low['rounds']
    if span <= 0: raise ValueError('Profiles must be ordered by increasing rounds')
    result = {}
    for function, item in high['functions'].items():
        base = low['functions'][function]
        row = {name: Fraction(item['classes'][name] - base['classes'][name], span) for name in CLASSES}
        row['total'] = sum(row.values())
        row['op_weight'] = Fraction(item['op_weight'] - base['op_weight'], span)
        row['entries'] = Fraction(item['entries'] - base['entries'], span)
        row['copy_bytes'] = Fraction(item['copy_bytes'] - base['copy_bytes'], span)
        row['fill_bytes'] = Fraction(item['fill_bytes'] - base['fill_bytes'], span)
        if any(row.values()): result[function] = {'name': item['name'], **row}
    return result


def totals(rows):
    keys = (*CLASSES, 'total', 'op_weight', 'entries', 'copy_bytes', 'fill_bytes')
    return {key: sum((row[key] for row in rows.values()), Fraction(0)) for key in keys}


def render(title, rows, limit=None):
    columns = ('total', 'op_weight', 'entries', *CLASSES, 'copy_bytes', 'fill_bytes')
    ordered = sorted(rows.values(), key=lambda row: (-row['total'], row['name']))
    summary = {'name': 'TOTAL', **totals(rows)}
    shown = ordered if limit is None else ordered[:limit]
    width = max([len(row['name']) for row in shown] + [8])
    lines = [title, ' '.join(['function'.ljust(width), *(column.rjust(11) for column in columns)])]
    for row in (summary, *shown):
        lines.append(' '.join([row['name'].ljust(width), *(f'{float(row[c]):11.2f}' for c in columns)]))
    return '\n'.join(lines)


def v8_summary(binary, symbol, rounds=10000, calls=8, *, node=None, names=None):
    """Tier and inlining decisions for symbol(rounds) repeated under default tiering."""
    node = node or shutil.which('node')
    if not node: raise RuntimeError('Node.js is required')
    names = {**function_names(binary), **(names or {})}
    label = lambda index: names.get(int(index), f'func[{index}]')
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / 'module.wasm'
        path.write_bytes(binary)
        done = subprocess.run([node, *NODE_FLAGS, '--trace-wasm-inlining', '--trace-wasm-compilation-times',
                               str(RUNNER), str(path), symbol, '0', '', *[str(rounds)] * calls],
                              capture_output=True, text=True, timeout=600)
    if done.returncode:
        raise RuntimeError('V8 trace run failed: ' + done.stderr)
    optimized, decisions, caps = set(), {}, set()
    outcomes = {'decided to inline': 'inlined', 'not enough inlining budget': 'no_budget',
                'not called often enough': 'cold'}
    for line in done.stdout.splitlines():
        compiled = re.match(r'Compiled function \S+#(\d+) using TurboFan', line)
        if compiled:
            optimized.add(label(compiled[1]))
            continue
        considered = re.match(r'\[function (\d+): in function (\d+), considering call #(\d+), case #(\d+), '
                              r'to function (\d+) .*?(?:budget=min\(\d+, (\d+)\).*?)?'
                              r'(decided to inline|not enough inlining budget|not called often enough)', line)
        if considered:
            top, inner, site, case, callee, cap, outcome = considered.groups()
            if cap: caps.add(int(cap))
            # A recompilation repeats its decisions; the last one describes the final code.
            decisions[(top, inner, site, case)] = (label(top), label(callee), outcomes[outcome])
    callers = {}
    for top, callee, outcome in decisions.values():
        row = callers.setdefault(top, {'inlined': 0, 'no_budget': 0, 'cold': 0, 'not_inlined': []})
        row[outcome] += 1
        if outcome != 'inlined': row['not_inlined'].append(callee)
    return {'turbofan': sorted(optimized), 'budget_caps': sorted(caps), 'callers': callers,
            'totals': {key: sum(row[key] for row in callers.values()) for key in ('inlined', 'no_budget', 'cold')}}


def direct_module(source):
    """Direct Wasm binary, its function names and its stack-pointer global."""
    from tools.checks.conformance import checked
    from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
    backend = DirectWasmBackend(checked(source))
    binary, manifest = backend.generate()
    names = {index: name for name, index in backend.functions.items()}
    names.update({index: 'helper:' + ':'.join(map(str, key)) for key, index in backend.helpers.items()})
    names.update({index: 'equality:' + ':'.join(map(str, key)) for key, index in backend.equalities.items()})
    return binary, manifest, names, getattr(backend, 'stack_global', 0)


def clang_module(source, directory):
    subprocess.run([sys.executable, str(ROOT / 'crank'), 'build', str(source), '--target', 'wasm',
                    '--release', '-o', str(directory)], check=True, capture_output=True, text=True, timeout=300)
    return (Path(directory) / 'module.wasm').read_bytes(), json.loads((Path(directory) / 'module.json').read_text())


def profile_source(source, function, low, high, engines=('direct', 'clang'), v8=False, *, simd_model=DEFAULT_SIMD_MODEL):
    result = {}
    source = Path(source)
    prebuilt = source.suffix == '.wasm' or source.is_dir()
    for engine in (('module',) if prebuilt else engines):
        if prebuilt:
            binary, names, stack_global = load_program(source, engine, None)
            symbol = function
        else:
            if engine == 'direct':
                binary, manifest, names, stack_global = direct_module(source)
            else:
                with tempfile.TemporaryDirectory() as directory:
                    binary, manifest = clang_module(source, directory)
                names, stack_global = None, 0
            symbol = manifest[function]['symbol']
        first, second = run(binary, symbol, (low, high), stack_global=stack_global,
                            names=names, simd_model=simd_model)
        result[engine] = {**_model_tag(simd_model), 'values': [first['value'], second['value']],
                          'rows': per_iteration(first, second)}
        if v8:
            result[engine]['v8'] = v8_summary(binary, symbol, names=names)
    return result


def load_program(program, engine, directory):
    """(binary, names, stack_global) of PROGRAM: a .crk source built by ENGINE, a .wasm file or a build directory."""
    program = Path(program)
    if program.is_dir(): program = program / 'module.wasm'
    if program.suffix == '.wasm':
        return program.read_bytes(), None, 0
    if engine == 'direct':
        binary, manifest, names, stack_global = direct_module(program)
    else:
        binary, manifest = clang_module(program, directory)
        names, stack_global = None, 0
    if '__run' not in manifest:
        raise ValueError(f'{program} has no main to run')
    return binary, names, stack_global


def count(program, data=b'', args=(), engine='direct', timeout=600, *, simd_model=DEFAULT_SIMD_MODEL):
    """Run PROGRAM's main once with DATA on stdin, like native_instruction_profile.count().

    Returns {'status', 'stdout', 'consumed', 'instructions', 'op_weight',
    'copy_bytes', 'fill_bytes', 'rows'}: instructions is the executed total of
    the whole run, start-up included; rows is the per-function split.
    """
    if args:
        raise ValueError('a Wasm main takes no program arguments')
    with tempfile.TemporaryDirectory() as directory:
        binary, names, stack_global = load_program(program, engine, directory)
    profile = run_main(binary, data, stack_global=stack_global, names=names, timeout=timeout, simd_model=simd_model)
    rows = whole_run(profile)
    summary = totals(rows)
    return {**_model_tag(simd_model), 'status': profile['status'], 'stdout': profile['stdout'], 'consumed': profile['consumed'],
            'instructions': int(summary['total']),
            **{key: int(summary[key]) for key in ('op_weight', 'copy_bytes', 'fill_bytes')}, 'rows': rows}


def _json_rows(rows):
    return {str(index): {k: (v if k == 'name' else float(v)) for k, v in row.items()} for index, row in rows.items()}


def main_mode(options):
    data = options.input.read_bytes() if options.input else b''
    prebuilt = options.source.suffix == '.wasm' or options.source.is_dir()
    engines = ('module',) if prebuilt else options.engine or ('direct', 'clang')
    result = {engine: count(options.source, data, options.args, engine, simd_model=options.simd_model) for engine in engines}
    if options.json:
        print(json.dumps({engine: {**{k: v for k, v in item.items() if k not in ('stdout', 'rows')},
                                   'totals': {k: float(v) for k, v in totals(item['rows']).items()},
                                   'functions': _json_rows(item['rows'])} for engine, item in result.items()}, indent=2))
        return
    for engine, item in result.items():
        print(render(f"{engine}: executed instructions, one run of main (status {item['status']}, "
                     f"{item['consumed']} input bytes read)", item['rows'], options.limit))
        print()


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('source', nargs='?', type=Path, default=Path('benchmarks/borrowing/main.crk'),
                        help='.crk source, .wasm module or a build directory')
    parser.add_argument('args', nargs='*', help='--main mode: program arguments (a Wasm main takes none)')
    parser.add_argument('--main', action='store_true',
                        help='Run uni_run (main) once instead of an export taking a round count')
    parser.add_argument('--input', type=Path, help='--main mode: file fed to stdin (default: empty); implies --main')
    parser.add_argument('--function', default='verify', help='Function name or exact export name for prebuilt Wasm')
    parser.add_argument('--simd-model', choices=(*_SIMD_MODELS, 'scalar'), default=DEFAULT_SIMD_MODEL,
                        help='Select a cost model (default: %(default)s)')
    parser.add_argument('--rounds', nargs=2, type=int, default=(0, 1024), metavar=('LOW', 'HIGH'))
    parser.add_argument('--engine', action='append', choices=('direct', 'clang'))
    parser.add_argument('--limit', type=int, help='Show only the heaviest N functions')
    parser.add_argument('--v8', action='store_true',
                        help='Also report TurboFan tier-up and inlining decisions under default tiering')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args()
    if args.simd_model == 'scalar':
        args.simd_model = None
    if args.simd_model and not args.json:
        print(f'SIMD cost model: {args.simd_model}')
    if args.main or args.input:
        if args.v8: parser.error('--v8 needs an export taking a round count, not --main')
        return main_mode(args)
    if args.args: parser.error('program arguments need --main')
    result = profile_source(Path(args.source), args.function, *args.rounds, args.engine or ('direct', 'clang'),
                            args.v8, simd_model=args.simd_model)
    if args.json:
        print(json.dumps({engine: {**_model_tag(args.simd_model), 'values': item['values'], 'v8': item.get('v8'), 'totals': {k: float(v) for k, v in totals(item['rows']).items()},
            'functions': _json_rows(item['rows'])} for engine, item in result.items()}, indent=2))
        return
    for engine, item in result.items():
        span = f'{args.function}({args.rounds[1]}) - {args.function}({args.rounds[0]})'
        print(render(f'{engine}: executed instructions per round, {span}', item['rows'], args.limit))
        if 'v8' in item:
            v8 = item['v8']
            print(f"V8 default tiering: TurboFan {len(v8['turbofan'])} functions, inlining {v8['totals']}, "
                  f"budget caps {v8['budget_caps']}")
            for caller, row in sorted(v8['callers'].items()):
                print(f"  {caller}: inlined {row['inlined']}, no budget {row['no_budget']}, cold {row['cold']}"
                      + (f"; not inlined: {', '.join(sorted(set(row['not_inlined'])))}" if row['not_inlined'] else ''))
        print()


if __name__ == '__main__':
    main()
