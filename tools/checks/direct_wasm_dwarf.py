"""Private DWARF 4 line-table probe for a finished Direct Wasm debug module.

Run from the root after a build with --target wasm --wasm-backend direct --line-table:
    python -m tools.checks.direct_wasm_dwarf OUT/module.wasm OUT/lines.wasm
    llvm-dwarfdump-22 --debug-line OUT/lines.wasm

Only statement addresses are represented. There are no compilation units,
variable locations, inline call stacks or debugger integration in this probe.
"""
import argparse
from pathlib import Path
import struct

from crank_lang.backends.direct_wasm.wasm_binary import sleb, uleb
from crank_lang.backends.shared.resource_profile import _Reader


def _sections(binary):
    reader = _Reader(binary)
    if reader.take(8) != b'\0asm\x01\0\0\0':
        raise ValueError('expected a core Wasm module')
    code = lines = None
    while reader:
        kind, length = reader.byte(), reader.leb()
        start = reader.pos
        payload = _Reader(reader.take(length))
        if kind == 10:
            if code is not None:
                raise ValueError('duplicate code section')
            code = start, payload
        elif kind == 0:
            name = payload.take(payload.leb())
            if name == b'.debug_line':
                raise ValueError('module already has .debug_line')
            if name == b'crank.lines':
                if lines is not None:
                    raise ValueError('duplicate crank.lines')
                lines = payload
    if code is None or lines is None:
        raise ValueError('expected Direct Wasm code and crank.lines (build with --line-table)')
    return code[0], code[1], lines


def _sequences(base, code, lines, file_count):
    # crank.lines resets at each body, after its length field. End the
    # preceding sequence at the actual body end, before the next length.
    remaining = code.leb()
    address = -base  # Wasm DWARF addresses are relative to the code payload.
    end, rows = None, []
    for _ in range(lines.leb()):
        address += lines.leb()
        file, line = lines.leb(), lines.leb()
        if not file:
            if rows:
                yield rows, end
            if line or not remaining:
                raise ValueError('unexpected function boundary in crank.lines')
            length = code.leb()
            if address != code.pos:
                raise ValueError('invalid function boundary in crank.lines')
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
        yield rows, end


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


def append_debug_line(binary):
    """Append one standard custom section without moving code or existing metadata."""
    base, code, lines = _sections(binary)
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
    for rows, end in _sequences(base, code, lines, count):
        unit += _program(rows, end)
    name = b'.debug_line'
    payload = uleb(len(name)) + name + struct.pack('<I', len(unit)) + unit
    return binary + b'\0' + uleb(len(payload)) + payload


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('module', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    if args.module.resolve() == args.output.resolve():
        parser.error('choose a separate output path')
    args.output.write_bytes(append_debug_line(args.module.read_bytes()))
