"""Private DWARF 4 line-table and subprogram probe for a finished Direct Wasm debug module.

Run from the root after a build with --target wasm --wasm-backend direct --line-table:
    python -m tools.checks.direct_wasm_dwarf OUT/module.wasm OUT/lines.wasm
    llvm-dwarfdump-22 --debug-line --debug-info --debug-loc OUT/lines.wasm

Named bodies with statement rows get subprogram entries. Named parameters
expose raw Wasm values until the first possible overwrite. An indirect argument
therefore shows its address. No source types, lexical locals or inline stacks
are inferred from the Wasm name section.

Pass --wasm-locals to inspect referenced scalar machine slots. These artificial
variables show current storage, including zero initialization and slot reuse.
Integer slots display unsigned bits because Wasm integer types lack signedness.

Pass --source PATH.crk to recompile a matching debug module and show
32/64-bit numeric bindings in straight-line function bodies. A mutable local
becomes visible after initialization and tracks updates in its dedicated
slot only if all expected stores survive as unconditional writes.
The explicitly provided source supplies the local names and signedness.
The rebuild must match byte for byte. Source-only changes such as renaming
a binding can leave the binary unchanged, so use the same revision.
Memory-backed modules expose only promoted scalar slots. Frame addresses,
aliases and functions with nested statements omit source locals.
"""
import argparse
from bisect import bisect_right
from collections import Counter
from pathlib import Path
import struct

from crank_lang.backends.direct_wasm.wasm_binary import VALTYPE, local_set, sleb, uleb
from crank_lang.backends.direct_wasm.wasm_code import (
    BLOCK, END, IF, LOCAL_GET, LOCAL_SET, LOCAL_TEE, LOOP, Unsupported, decode,
)
from crank_lang.backends.shared.resource_profile import _Reader
from crank_lang.integer_types import INTEGER_TYPES


def _name_map(reader, names, kind):
    for _ in range(reader.leb()):
        index = reader.leb()
        symbol = bytes(reader.take(reader.leb()))
        if index in names or b'\0' in symbol:
            raise ValueError(f'invalid {kind} name map')
        names[index] = symbol


def _read_names(payload, names, locals_by_function):
    while payload:
        kind = payload.byte()
        subsection = _Reader(payload.take(payload.leb()))
        if kind == 1:
            _name_map(subsection, names, 'function')
        elif kind == 2:
            for _ in range(subsection.leb()):
                function = subsection.leb()
                _name_map(subsection, locals_by_function.setdefault(function, {}), 'local')
        else:
            continue
        if subsection:
            raise ValueError('unexpected trailing name data')


# DW_AT_name, DW_AT_encoding and DW_AT_byte_size for raw machine values.
_SLOT_TYPES = {
    0x7f: (b'wasm.i32', 0x07, 4),  # DW_ATE_unsigned
    0x7e: (b'wasm.i64', 0x07, 8),
    0x7d: (b'wasm.f32', 0x04, 4),  # DW_ATE_float
    0x7c: (b'wasm.f64', 0x04, 8),
}


# Source types whose values occupy the entire Wasm slot.
_SOURCE_TYPES = {
    name: (VALTYPE[row.wasm_value][0], 0x05 if row.signed else 0x07)
    for name, row in INTEGER_TYPES.items() if row.bits in (32, 64)
}
_SOURCE_TYPES.update({'f32': (0x7d, 0x04), 'f64': (0x7c, 0x04)})


def _source_bindings(source, binary):
    from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend, FunctionEmitter
    from crank_lang.backends.direct_wasm.direct_wasm_memory import MemoryEmitter
    from tools.checks.conformance import checked

    class ProbeBackend(DirectWasmBackend):
        def drop_functions(self, indices):
            # Re-emission needs the callees that were later inlined away.
            self.original_functions = self.functions.copy()
            super().drop_functions(indices)

    backend = ProbeBackend(checked(Path(source)))
    backend.trap_reports = backend.line_table = True
    if backend.generate()[0] != binary:
        raise ValueError('source does not reproduce the Direct Wasm debug module')

    class ProbeEmitter(MemoryEmitter if backend.memory else FunctionEmitter):
        def statement(self, node):
            before = len(self.locals)
            code = super().statement(node)
            if node.kind == 'bind' and len(self.locals) > before:
                # A promoted scalar allocates its own final local after its
                # initializer. Memory addresses are bytecode, not slot indices.
                slot = self.env.get(node.value)
                arity = self.param_count if backend.memory else len(self.params)
                if (type(slot) is int and slot == arity + len(self.locals) - 1
                        and code.endswith(local_set(slot))):
                    self.allocated[id(node)] = slot
            return code

    kept = tuple(backend.functions)
    backend.functions = getattr(backend, 'original_functions', backend.functions)
    bindings = {}
    for name in kept:
        fn = backend.ir.functions[name]
        if any(n.kind not in ('bind', 'assign', 'return') for n in fn.children):
            continue
        if not any(n.kind == 'bind' and n.attrs['resolved'].name in _SOURCE_TYPES for n in fn.children):
            continue
        targets = [n.children[0] for n in fn.children if n.kind == 'assign']
        if any(n.kind != 'name' or 'binding' not in n.attrs for n in targets):
            continue
        # Count assignments by source binding identity, never just spelling.
        updates = Counter(n.attrs['binding'] for n in targets)
        # Observe allocations before inlining and frame rewrites append
        # locals. MemoryEmitter.generate also reserves the saved stack pointer
        # before the first source statement, even for an elided frame.
        emitter = ProbeEmitter(backend, fn)
        emitter.allocated = {}
        if backend.memory:
            emitter.elide_frame = name in backend.frameless
            emitter.generate()
        else:
            emitter.block(fn.children)
        found = {}
        for node in fn.children:
            if node.kind == 'return':
                break
            if id(node) not in emitter.allocated:
                continue
            ty = node.attrs['resolved'].name
            if (ty in _SOURCE_TYPES and 'binding' in node.attrs
                    and node.value == node.token.text and node.value != '_'):
                if backend.memory and not emitter.can_promote(node, node.attrs['resolved']):
                    continue
                count = updates[node.attrs['binding']] if node.attrs.get('mutable') else 0
                found[emitter.allocated[id(node)]] = (node.value.encode(), ty, 1 + count)
        if found:
            bindings[name.encode()] = found
    return bindings


def _slots(body, arity, names, wasm_locals, bindings):
    # Direct Wasm names source parameters using their actual ABI indices.
    # Hidden result and "using" slots can leave gaps. A named non-parameter
    # local has no lexical scope information, so leave it out.
    slots = {i: name for i, name in names.items() if i < arity and name}
    machine = {}
    if not slots and not wasm_locals and not bindings:
        return {}, machine, {}
    reader = _Reader(body)
    # Keep run-length declarations compressed even for huge local counts.
    bounds, types, total = [], [], arity
    for _ in range(reader.leb()):
        total += reader.leb()
        bounds.append(total)
        types.append(reader.byte())
    # A branch can only jump backwards to an enclosing loop. A write in
    # such a loop can be observed on the next iteration even before that
    # write's PC. Stop at the outermost enclosing loop in that case.
    pc = reader.pos
    limits, blocks, writes = {}, [], {}
    try:
        for opcode, index, raw in decode(body[reader.pos:]):
            if wasm_locals and opcode in (LOCAL_GET, LOCAL_SET, LOCAL_TEE) and index >= arity:
                if index >= total:
                    raise ValueError('invalid Wasm local index')
                ty = types[bisect_right(bounds, index)]
                if ty in _SLOT_TYPES:
                    machine[index] = ty
            if opcode in (LOCAL_SET, LOCAL_TEE) and index in bindings:
                # The initializer must dominate later instructions. Reject the
                # entire location if any write is conditional or inside a loop.
                low, count = writes.get(index, (pc + len(raw), 0))
                if blocks or not arity <= index < total:
                    low = None
                writes[index] = low, count + 1
            if opcode in (BLOCK, IF, LOOP):
                outer = blocks[-1] if blocks else None
                blocks.append(pc if opcode == LOOP and outer is None else outer)
            elif opcode == END and blocks:
                blocks.pop()
            elif opcode in (LOCAL_SET, LOCAL_TEE) and index in slots:
                limit = blocks[-1] if blocks and blocks[-1] is not None else pc
                limits[index] = min(limits.get(index, limit), limit)
            pc += len(raw)
    except Unsupported:
        return {}, {}, {}
    variables = {}
    for index, (low, count) in writes.items():
        name, ty, expected = bindings[index]
        # Missing or additional writes could indicate a rewrite or slot reuse.
        if low is None or count != expected:
            continue
        carrier, encoding = _SOURCE_TYPES[ty]
        if low < pc and types[bisect_right(bounds, index)] == carrier:
            source_type = (ty.encode(), encoding, _SLOT_TYPES[carrier][2])
            variables[index] = (name, source_type, (low, pc))
    # Relative to the body start. None denotes a whole-body location.
    return {i: (name, (reader.pos, limits[i]) if i in limits else None)
            for i, name in slots.items() if limits.get(i, pc) > reader.pos}, machine, variables


def _sections(binary):
    reader = _Reader(binary)
    if reader.take(8) != b'\0asm\x01\0\0\0':
        raise ValueError('expected a core Wasm module')
    code = lines = None
    imports, names, locals_by_function = 0, {}, {}
    arities, functions = [], []
    while reader:
        kind, length = reader.byte(), reader.leb()
        start = reader.pos
        payload = _Reader(reader.take(length))
        if kind == 1:
            for _ in range(payload.leb()):
                if payload.byte() != 0x60:
                    raise ValueError('expected a Direct Wasm function type')
                params, results = payload.take(payload.leb()), payload.take(payload.leb())
                if any(t not in (0x7f, 0x7e, 0x7d, 0x7c) for group in (params, results) for t in group):
                    raise ValueError('expected scalar Direct Wasm signature')
                arities.append(len(params))
            if payload:
                raise ValueError('unexpected trailing type data')
        elif kind == 2:
            # Direct Wasm imports functions only. They consume function
            # indices but have no entries in the code section.
            imports = payload.leb()
            for _ in range(imports):
                payload.take(payload.leb())
                payload.take(payload.leb())
                if payload.byte() != 0:
                    raise ValueError('expected only Direct Wasm function imports')
                payload.leb()
            if payload:
                raise ValueError('unexpected trailing import data')
        elif kind == 3:
            for _ in range(payload.leb()):
                signature = payload.leb()
                if signature >= len(arities):
                    raise ValueError('invalid function type index')
                functions.append(arities[signature])
            if payload:
                raise ValueError('unexpected trailing function data')
        elif kind == 10:
            if code is not None:
                raise ValueError('duplicate code section')
            code = start, payload
        elif kind == 0:
            name = payload.take(payload.leb())
            if name in (b'.debug_line', b'.debug_info', b'.debug_abbrev', b'.debug_loc'):
                raise ValueError(f'module already has {bytes(name).decode()}')
            if name == b'name':
                _read_names(payload, names, locals_by_function)
            if name == b'crank.lines':
                if lines is not None:
                    raise ValueError('duplicate crank.lines')
                lines = payload
    if code is None or lines is None:
        raise ValueError('expected Direct Wasm code and crank.lines (build with --line-table)')
    # Join unified indices to the code section's defined-function order.
    metadata = [(names.get(i), arity, locals_by_function.get(i, {}))
                for i, arity in enumerate(functions, imports)]
    return code[0], code[1], lines, metadata


def _sequences(base, code, lines, file_count, metadata):
    # crank.lines resets at each body, after its length field. End the
    # preceding sequence at the actual body end, before the next length.
    remaining = code.leb()
    if remaining != len(metadata):
        raise ValueError('inconsistent function and code counts')
    address = -base  # Wasm DWARF addresses are relative to the code payload.
    end, rows = None, []
    index = -1
    for _ in range(lines.leb()):
        address += lines.leb()
        file, line = lines.leb(), lines.leb()
        if not file:
            if rows:
                yield index, start, rows, end
            if line or not remaining:
                raise ValueError('unexpected function boundary in crank.lines')
            length = code.leb()
            if address != code.pos:
                raise ValueError('invalid function boundary in crank.lines')
            index += 1
            start = code.pos
            code.take(length)
            remaining -= 1
            end, rows = code.pos, []
        else:
            if end is None or address >= end or file > file_count or not line:
                raise ValueError('invalid statement in crank.lines')
            rows.append((address, file, line))
    if remaining or code or lines:
        raise ValueError('inconsistent code and crank.lines lengths')
    if rows:
        yield index, start, rows, end


def _program(rows, end):
    address, file, line = rows[0][0], 1, 1
    program = bytearray(b'\x00\x05\x02' + struct.pack('<I', address))  # DW_LNE_set_address
    for target, source, number in rows:
        if source != file:
            program += b'\x04' + uleb(source)  # DW_LNS_set_file
        if number != line:
            program += b'\x03' + sleb(number - line, 64)  # DW_LNS_advance_line
        if target != address:
            program += b'\x02' + uleb(target - address)  # DW_LNS_advance_pc
        program += b'\x01'  # DW_LNS_copy
        address, file, line = target, source, number
    program += b'\x02' + uleb(end - address) + b'\x00\x01\x01'  # DW_LNE_end_sequence
    return program


def _custom(name, data):
    payload = uleb(len(name)) + name + data
    return b'\0' + uleb(len(payload)) + payload


def _unit(data):
    return struct.pack('<I', len(data)) + data


def _local_value(index):
    # DW_OP_WASM_location (local, index), DW_OP_stack_value
    return b'\xed\x00' + uleb(index) + b'\x9f'


def _debug_info(subprograms):
    # DWARF 4, DWARF32, wasm32. Inline names avoid a separate string table.
    # Both low_pc and high_pc use DW_FORM_addr, with exclusive high_pc.
    abbrev = bytes([
        1, 0x11, 1,  # DW_TAG_compile_unit, children
        0x10, 0x17,  # DW_AT_stmt_list, DW_FORM_sec_offset
        0x11, 1, 0x12, 1, 0, 0,
        2, 0x2e, 0,  # DW_TAG_subprogram, no children
        0x03, 0x08,  # DW_AT_name, DW_FORM_string
        0x11, 1, 0x12, 1, 0, 0,
        3, 0x2e, 1,  # DW_TAG_subprogram with parameters
        0x03, 0x08, 0x11, 1, 0x12, 1, 0, 0,
        4, 0x05, 0,  # DW_TAG_formal_parameter
        0x03, 0x08,  # DW_AT_name, DW_FORM_string
        0x02, 0x18,  # DW_AT_location, DW_FORM_exprloc
        0, 0,
        5, 0x05, 0,  # DW_TAG_formal_parameter with a location list
        0x03, 0x08,  # DW_AT_name, DW_FORM_string
        0x02, 0x17,  # DW_AT_location, DW_FORM_sec_offset
        0, 0,
    ])
    used_types = set()
    for name, _, _, _, machine, variables in subprograms:
        if name:
            used_types.update(_SLOT_TYPES[ty] for ty in machine.values())
            used_types.update(ty for _, ty, _ in variables.values())
    if used_types:
        abbrev += bytes([
            6, 0x34, 0,  # DW_TAG_variable
            0x03, 0x08,  # DW_AT_name, DW_FORM_string
            0x34, 0x19,  # DW_AT_artificial, DW_FORM_flag_present
            0x49, 0x13,  # DW_AT_type, DW_FORM_ref4
            0x02, 0x18,  # DW_AT_location, DW_FORM_exprloc
            0, 0,
            8, 0x34, 0,  # DW_TAG_variable, source name, type and location list
            0x03, 0x08, 0x49, 0x13, 0x02, 0x17, 0, 0,
            7, 0x24, 0,  # DW_TAG_base_type
            0x03, 0x08,  # DW_AT_name, DW_FORM_string
            0x3e, 0x0b,  # DW_AT_encoding, DW_FORM_data1
            0x0b, 0x0b,  # DW_AT_byte_size, DW_FORM_data1
            0, 0,
        ])
    abbrev += b'\0'
    locations = bytearray()
    base = subprograms[0][1]
    info = bytearray(struct.pack('<HIB', 4, 0, 4))
    info += b'\x01' + struct.pack('<III', 0, base, subprograms[-1][2])
    references = {}
    for ty in sorted(used_types):
        references[ty] = len(info) + 4  # ref4 includes the CU length field
        label, encoding, size = ty
        info += b'\x07' + label + b'\0' + bytes([encoding, size])

    def location_list(start, index, span):
        low, high = span
        location = _local_value(index)
        offset = len(locations)
        # DWARF 4 location list offsets are relative to the CU low_pc.
        locations.extend(struct.pack('<IIH', start - base + low, start - base + high, len(location)))
        locations.extend(location + bytes(8))
        return struct.pack('<I', offset)

    for name, start, end, slots, machine, variables in subprograms:
        if not name:
            continue
        info.append(3 if slots or machine or variables else 2)
        info += name + b'\0' + struct.pack('<II', start, end)
        for index, (parameter, span) in sorted(slots.items()):
            location = _local_value(index)
            if span is None:
                info += b'\x04' + parameter + b'\0' + uleb(len(location)) + location
            else:
                info += b'\x05' + parameter + b'\0' + location_list(start, index, span)
        for index, (variable, ty, span) in sorted(variables.items()):
            info += b'\x08' + variable + b'\0' + struct.pack('<I', references[ty])
            info += location_list(start, index, span)
        for index, ty in sorted(machine.items()):
            # Wasm locals are always initialized and retain their index and
            # storage type across all assignments, even across control flow.
            location = _local_value(index)
            info += b'\x06' + f'wasm.local[{index}]'.encode() + b'\0'
            info += struct.pack('<I', references[_SLOT_TYPES[ty]]) + uleb(len(location)) + location
        if slots or machine or variables:
            info += b'\0'
    info += b'\0'
    sections = _custom(b'.debug_abbrev', abbrev)
    if locations:
        sections += _custom(b'.debug_loc', locations)
    return sections + _custom(b'.debug_info', _unit(info))


def append_debug_line(binary, *, wasm_locals=False, source=None):
    """Append debug sections without moving code or existing metadata."""
    base, code, lines, metadata = _sections(binary)
    bindings = _source_bindings(source, binary) if source is not None else {}
    # Minimum instruction length, max ops, default is_stmt, line base/range,
    # opcode base, standard opcode operand counts, empty directory table.
    header = bytearray(struct.pack('<BBBbBB', 1, 1, 1, -5, 14, 13))
    header += bytes([0, 1, 1, 1, 1, 0, 0, 0, 1, 0, 0, 1, 0])
    count = lines.leb()
    for _ in range(count):
        name = bytes(lines.take(lines.leb()))
        if not name or b'\0' in name:
            raise ValueError('invalid source file name')
        header += name + bytes(4)  # NUL terminator, directory, mtime and size
    header += b'\0'
    unit = bytearray(struct.pack('<HI', 4, len(header))) + header
    subprograms = []
    for index, start, rows, end in _sequences(base, code, lines, count, metadata):
        unit += _program(rows, end)
        name, arity, local_names = metadata[index]
        slots, machine, variables = _slots(code.data[start:end], arity, local_names, wasm_locals,
                                           bindings.get(name, {}))
        subprograms.append((name, start, end, slots, machine, variables))
    result = binary + _custom(b'.debug_line', _unit(unit))
    return result + _debug_info(subprograms) if subprograms else result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('module', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--wasm-locals', action='store_true', help='include artificial Wasm slot variables')
    parser.add_argument('--source', type=Path, help='verify a Crank entry file and map scalar locals')
    args = parser.parse_args()
    if args.output.resolve() in (args.module.resolve(), args.source and args.source.resolve()):
        parser.error('choose a separate output path')
    try:
        extended = append_debug_line(args.module.read_bytes(), wasm_locals=args.wasm_locals, source=args.source)
    except ValueError as error:
        parser.error(str(error))
    args.output.write_bytes(extended)
