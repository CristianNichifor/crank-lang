"""Check packed comparisons, selection and pairwise addition in native code."""
import argparse
import json
from pathlib import Path
import platform
import re
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT))

from crank_lang.backends.c.backend import CBackend
from crank_lang.frontend.modules import compile_path
from tools.checks.simd_native_probe.run import LANES, execute


MASK_LANES = {**LANES, "f32": 32, "f64": 64}
OPERATIONS = ("equal", "less", "less_equal", "select")
X86 = ("x86_64", "amd64")
ARM64 = ("aarch64", "arm64")
TARGETS = X86 + ARM64
FLAGS = ["-std=c11", "-O2", "-fno-inline", "-fno-vectorize", "-fno-slp-vectorize", "-Werror"]


def fixture_for(output):
    """Call every specialization from a slice ABI with runtime operands."""
    source = ['import "base:simd"', 'import "core:simd_mask"', 'import "core:simd_float"']
    for ty, bits in MASK_LANES.items():
        n = 128 // bits
        source.extend(["", f'type Mask_{ty} = simd_mask.Mask(simd.Vector({ty}, {n}))',
                       "", f'export extern "C" fn mask_{ty}(a: []{ty}, b: []{ty}, bits: u32,'
                       f' out_bits: mut []u32, out: mut []{ty}) -> {ty} {{'])
        for name, arg in (("x", "a"), ("y", "b")):
            lanes = ", ".join(f"{arg}[{i}]" for i in range(n))
            source.append(f"    let {name} = simd.from_array([{n}]{ty} {{ {lanes} }})")
        for i, op in enumerate(OPERATIONS[:-1]):
            source.append(f"    out_bits[{i}] = simd_mask.{op}(x, y).bits")
        source.extend([f"    let selected = simd_mask.select(Mask_{ty} {{ bits }}, x, y)",
                       "    let lanes = simd.to_array(selected)",
                       f"    for i in 0..{n} {{ out[i] = lanes[i] }}",
                       f"    return simd.extract(selected, {n - 1})", "}"])
    source.extend(["", 'export extern "C" fn sum_pairs(a: []f32) -> f32 {',
                   "    let x = simd.from_array([4]f32 { a[0], a[1], a[2], a[3] })",
                   "    return simd_float.reduce_add(x)", "}"])
    fixture = output / "masks.crk"
    fixture.write_text("\n".join(source) + "\n")
    return fixture


def emit(checker, enabled):
    backend = CBackend(checker, profile="freestanding", experimental_simd_int=enabled)
    backend._native_simd = enabled
    source, _ = backend.generate()
    symbols = {}
    for fn in backend.ir.functions.values():
        match = re.fullmatch(r"m[0-9]+__(equal|less|less_equal|select|reduce_add)__ct_[0-9]+", fn.value)
        if not match:
            continue
        vector = fn.attrs["params"][-1].attrs["type"]
        ty = backend.ir.records[vector.name].attrs["simd_shape"].elem.name
        key = match[1], ty
        if key in symbols:
            raise RuntimeError(f"Duplicate specialization for {key}")
        symbols[key] = backend.function_symbols[fn.value]
    expected = {(op, ty) for op in OPERATIONS for ty in MASK_LANES}
    if symbols.keys() != expected | {("reduce_add", "f32")}:
        raise RuntimeError(f"Incomplete specializations: {sorted(symbols)}")
    return source, symbols


def packed_instructions(arch, op, ty):
    bits = MASK_LANES[ty]
    if op == "reduce_add":
        if arch in X86:
            return (r"\bv?addps\b", r"\bv?addss\b")
        return (r"\bfaddp?\s+v[0-9]+\.(?:2|4)s\b", r"\bfaddp?\s+s[0-9]+,")
    if ty.startswith("f") and op != "select":
        if arch in X86:
            test = {"equal": "eq", "less": "lt", "less_equal": "le"}[op]
            return (rf"\bv?cmp{test}p{'s' if bits == 32 else 'd'}\b",)
        test = {"equal": "eq", "less": "gt", "less_equal": "ge"}[op]
        return (rf"\bfcm{test}\s+v[0-9]+\.{'4s' if bits == 32 else '2d'}\b",)
    if arch in X86:
        # SSE2 compares 32-bit halves when synthesizing a 64-bit comparison.
        lane = {8: "b", 16: "w", 32: "d", 64: "[dq]"}[bits]
        equality = rf"\bv?pcmpeq{lane}\b"
        if op == "select":
            return (equality, r"\bv?(?:pand|andps|andpd)\b",
                    r"\bv?(?:pandn|andnps|andnpd)\b", r"\bv?(?:por|orps|orpd)\b")
        if op == "equal":
            return (equality,)
        ordered = rf"pcmpgt{lane}"
        if ty == "u8":
            ordered += "|pminub|pmaxub|psubusb"
        elif ty == "u16":
            ordered += "|pminuw|pmaxuw|psubusw"
        elif ty == "u32":
            ordered += "|pminud|pmaxud"
        return (rf"\bv?(?:{ordered})\b",)
    shape = {8: "16b", 16: "8h", 32: "4s", 64: "2d"}[bits]
    if op == "select":
        return (rf"\b(?:cmeq|cmtst)\s+v[0-9]+\.{shape}\b",
                r"\b(?:bsl|bit|bif)\s+v[0-9]+\.16b\b")
    opcode = "cmeq" if op == "equal" else "cmgt|cmge" if ty.startswith("i") else "cmhi|cmhs"
    return (rf"\b(?:{opcode})\s+v[0-9]+\.{shape}\b",)


def check_codegen(asm, symbols, arch, enabled):
    """Require the instructions inside the concrete bundled operation body."""
    bodies = dict(re.findall(r"(?m)^[ \t]*[0-9a-f]+ <_?([^>]+)>:\n"
                             r"((?:[ \t]*[0-9a-f]+:.*\n)+)", asm))
    report = {}
    for (op, ty), symbol in symbols.items():
        body = bodies.get(symbol)
        if body is None:
            raise RuntimeError(f"Missing specialization {op} {ty} ({symbol})")
        patterns = packed_instructions(arch, op, ty)
        if enabled and op in {"equal", "less", "less_equal"} and ty in {"u8", "i8"}:
            # The comparison alone says nothing about extracting its lane bits.
            packing = r"\bv?pmovmskb\b" if arch in X86 else r"\baddv\s+h[0-9]+,\s*v[0-9]+\.8h\b"
            patterns = (*patterns, packing)
        lines = [line.strip() for line in body.splitlines() if "nop" not in line]
        matched = [line for line in lines if any(re.search(pattern, line) for pattern in patterns)]
        found = [any(re.search(pattern, line) for line in matched) for pattern in patterns]
        if (enabled and not all(found)) or (not enabled and all(found)):
            mode = "vector" if enabled else "scalar"
            raise RuntimeError(f"Unexpected {mode} code for {op} {ty} ({symbol}): {matched}")
        report.setdefault(op, {})[ty] = {"instructions": len(lines), "packed": matched}
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", help="Cross-compile and inspect without executing")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    arch = args.target.split("-")[0] if args.target else platform.machine().lower()
    if arch not in TARGETS:
        parser.error("Expected x86-64 or AArch64")
    output = args.output.resolve() if args.output else ROOT / "outputs/simd-native-probe" / ("masks-" + arch)
    output.mkdir(parents=True, exist_ok=True)
    _, checker, diagnostics, _ = compile_path(fixture_for(output))
    if diagnostics:
        raise RuntimeError(diagnostics)
    target = ["--target=" + args.target, "-ffreestanding"] if args.target else []
    if arch in X86:
        target.append("-march=x86-64")
    report = {}
    for mode in ("scalar", "vector"):
        source, symbols = emit(checker, mode == "vector")
        path = output / f"{mode}.c"
        path.write_text(source)
        obj = path.with_suffix(".o")
        execute(["clang", *FLAGS, *target, "-c", str(path), "-o", str(obj)])
        asm = execute(["llvm-objdump", "-d", "--no-show-raw-insn", str(obj)])
        path.with_suffix(".asm").write_text(asm)
        report[mode] = {"codegen": check_codegen(asm, symbols, arch, mode == "vector")}
        if not args.target:
            exe = output / f"{mode}-ubsan"
            execute(["clang", *FLAGS, "-fsanitize=undefined", "-fno-sanitize-recover=all",
                     str(path), str(HERE / "masks.c"), "-o", str(exe)])
            report[mode]["runtime"] = execute([str(exe)]).strip()
    (output / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    print(f"SIMD mask and pairwise sum probe passed. Report: {output / 'report.json'}")


if __name__ == "__main__":
    main()
