"""Verify native integer equality and inspect static Clang codegen."""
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
from crank_lang.integer_types import FIXED_WIDTH_INTEGERS, INTEGER_TYPES
from tools.checks.simd_native_probe.run import execute


SHAPES = sorted(FIXED_WIDTH_INTEGERS)


def emit(checker, enabled):
    backend = CBackend(checker, profile="freestanding", experimental_narrow_compare=enabled,
                       experimental_wide_compare=enabled)
    source, _ = backend.generate()
    for ty in SHAPES:
        name = f"equal_{ty}"
        arg = backend.ctype(backend.ir.functions[name].attrs["params"][0].attrs["type"])
        source += (f"\n__attribute__((used, noinline)) int probe_{ty}({arg} a, {arg} b) "
                   f"{{ return {backend.function_symbols[name]}(a, b); }}\n")
    return source


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", help="Cross-compile and inspect without executing")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    arch = args.target.split("-")[0] if args.target else platform.machine().lower()
    if arch in ("x86_64", "amd64"):
        # LLVM can compare bytes for 16-bit lanes or halves for 64-bit lanes.
        compare = {8: r"\bv?pcmpeqb\b", 16: r"\bv?pcmpeq[bw]\b",
                   32: r"\bv?pcmpeqd\b", 64: r"\bv?pcmpeq[dq]\b"}
    elif arch in ("arm64", "aarch64"):
        compare = {bits: rf"\bcmeq\s+v\d+\.{shape}\b"
                   for bits, shape in ((8, "16b"), (16, "8h"), (32, "4s"), (64, "2d"))}
    else:
        parser.error("Expected x86-64 or arm64")
    output = args.output.resolve() if args.output else ROOT / "outputs" / "simd-native-probe" / arch
    output.mkdir(parents=True, exist_ok=True)
    _, checker, diagnostics, _ = compile_path(HERE / "compare.crk")
    if diagnostics:
        raise RuntimeError(diagnostics)
    report = {}
    for mode in ("scalar", "vector"):
        source = output / f"{mode}.c"
        source.write_text(emit(checker, mode == "vector"))
        obj = output / f"{mode}.o"
        target = ["--target=" + args.target, "-ffreestanding"] if args.target else []
        flags = ["clang", "-O2", "-std=c11", "-Werror"]
        execute([*flags, *target, "-c", str(source), "-o", str(obj)])
        disassembly = execute(["llvm-objdump", "-d", "--no-show-raw-insn", str(obj)])
        (output / f"{mode}.asm").write_text(disassembly)
        report[mode] = {}
        for ty in SHAPES:
            match = re.search(rf"(?m)^\s*[0-9a-f]+ <_?probe_{ty}>:\n((?:\s*[0-9a-f]+:.*\n)+)", disassembly)
            if not match or (mode == "vector" and not re.search(compare[INTEGER_TYPES[ty].bits], match[1])):
                raise RuntimeError(f"Missing {mode} comparison for {ty}")
            report[mode][ty] = sum("nop" not in line for line in match[1].splitlines())
        if not args.target:
            exe = output / f"{mode}-ubsan"
            execute([*flags, "-fsanitize=undefined", "-fno-sanitize-recover=all",
                     str(source), str(HERE / "compare.c"), "-o", str(exe)])
            execute([str(exe)])
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
