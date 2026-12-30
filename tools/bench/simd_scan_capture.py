"""Capture linked GNU binutils output from the measured Linux library after timing."""
import hashlib
import json
import re
import subprocess


def export_sites(symbols, assembly, exports):
    # Dynamic symbol ranges exclude alignment padding and out-of-line helpers.
    # objdump labels alone don't distinguish aliases at the same address.
    ranges = {}
    for line in symbols.splitlines():
        fields = line.split()
        if len(fields) == 4 and fields[2] == "T" and fields[3] in exports:
            address, size, _, name = fields
            ranges[name] = (int(address, 16), int(size, 16))

    instructions = {}
    for line in assembly.splitlines():
        match = re.fullmatch(r"\s*([0-9a-f]+):\s+(\S+).*", line)
        if match:
            instructions[int(match[1], 16)] = (match[2], line.strip())

    # Static call instructions only, excluding tail jumps. Preserve full .text
    # so the reader can follow a wrapper into its kernel and inspect loops.
    result = {}
    for name in exports:
        if name not in ranges:
            raise ValueError(f"missing exported text symbol {name}")
        start, size = ranges[name]
        if not size or start not in instructions:
            raise ValueError(f"missing disassembly for {name}")
        calls = [line for address, (op, line) in instructions.items()
                 if start <= address < start + size and op in ("call", "callq", "bl", "blr")]
        result[name] = {"address": hex(start), "symbol_bytes": size, "static_call_sites": calls}
    return result


def capture(path, directory, module_sha256, exports):
    if hashlib.sha256(path.read_bytes()).hexdigest() != module_sha256:
        raise ValueError("scan library differs from the measured module")
    symbols = subprocess.check_output(["nm", "-D", "-S", "--defined-only", path], text=True, timeout=30)
    assembly = subprocess.check_output(["objdump", "-d", "--no-show-raw-insn", "-j", ".text", path],
                                       text=True, timeout=30)
    report = {"format": "crank.simd-scan.code.v1", "module_sha256": module_sha256,
              "exports": export_sites(symbols, assembly, exports)}
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "module.asm").write_text(assembly, encoding="utf-8")
    (directory / "exports.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
