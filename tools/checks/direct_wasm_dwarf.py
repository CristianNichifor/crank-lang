"""Private DWARF 4 line-table and subprogram probe for a finished Direct Wasm debug module.

Run from the root after a build with --target wasm --wasm-backend direct --line-table:
    python -m tools.checks.direct_wasm_dwarf OUT/module.wasm OUT/lines.wasm
    llvm-dwarfdump-22 --debug-line --debug-info OUT/lines.wasm

Named bodies with statement rows get subprogram entries. There are no
variable locations, inline call stacks or debugger integration in this probe.
"""
import argparse
from pathlib import Path
import struct

from crank_lang.backends.direct_wasm.wasm_binary import sleb, uleb
from crank_lang.backends.shared.resource_profile import _Reader


def _read_names(payload, names):
    while payload:
        kind = payload.byte()
        subsection = _Reader(payload.take(payload.leb()))
        if kind != 1:  # function names
            continue
        for _ in range(subsection.leb()):
            index = subsection.leb()
            symbol = bytes(subsection.take(subsection.leb()))
            if index in names or b'\0' in symbol:
                raise ValueError('invalid function name map')
            names[index] = symbol
        if subsection:
            raise ValueError('unexpected trailing function name data')


def _sections(binary):
    reader = _Reader(binary)
    if reader.take(8) != b'\0asm\x01\0\0\0':
        raise ValueError('expected a core Wasm module')
    code = lines = None
    imports, names = 0, {}
    while reader:
        kind, length = reader.byte(), reader.leb()
        start = reader.pos
        payload = _Reader(reader.take(length))
        if kind == 2:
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
        elif kind == 10:
            if code is not None:
                raise ValueError('duplicate code section')
            code = start, payload
        elif kind == 0:
            name = payload.take(payload.leb())
            if name in (b'.debug_line', b'.debug_info', b'.debug_abbrev'):
                raise ValueError(f'module already has {bytes(name).decode()}')
            if name == b'name':
                _read_names(payload, names)
            if name == b'crank.lines':
                if lines is not None:
                    raise ValueError('duplicate crank.lines')
                lines = payload
    if code is None or lines is None:
        raise ValueError('expected Direct Wasm code and crank.lines (build with --line-table)')
    return code[0], code[1], lines, imports, names


def _sequences(base, code, lines, file_count, imports):
    # crank.lines resets at each body, after its length field. End the
    # preceding sequence at the actual body end, before the next length.
    remaining = code.leb()
    address = -base  # Wasm DWARF addresses are relative to the code payload.
    end, rows = None, []
    index = imports - 1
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
        0,
    ])
    info = bytearray(struct.pack('<HIB', 4, 0, 4))
    info += b'\x01' + struct.pack('<III', 0, subprograms[0][1], subprograms[-1][2])
    for name, start, end in subprograms:
        if not name:
            continue
        info += b'\x02' + name + b'\0' + struct.pack('<II', start, end)
    info += b'\0'
    return _custom(b'.debug_abbrev', abbrev) + _custom(b'.debug_info', _unit(info))


def append_debug_line(binary):
    """Append debug sections without moving code or existing metadata."""
    base, code, lines, imports, names = _sections(binary)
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
    for index, start, rows, end in _sequences(base, code, lines, count, imports):
        unit += _program(rows, end)
        subprograms.append((names.get(index), start, end))
    result = binary + _custom(b'.debug_line', _unit(unit))
    return result + _debug_info(subprograms) if subprograms else result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('module', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    if args.module.resolve() == args.output.resolve():
        parser.error('choose a separate output path')
    args.output.write_bytes(append_debug_line(args.module.read_bytes()))
