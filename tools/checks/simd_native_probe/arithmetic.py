"""Exercise core:simd_int with the existing all-width slice ABI and runtime oracle."""
import argparse
from pathlib import Path
import platform
import re
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT))

from tools.checks.simd_native_probe.run import LANES, emit, execute


def fixture_for(output, operation):
    # Retain the same export names and wrappers for the independent C oracle.
    template = (HERE / "integer.crk").read_text()
    fixture = output / f"{operation}.crk"
    fixture.write_text('import "core:simd_int"\n' +
                       template.replace("simd.wrapping_add", f"simd_int.wrapping_{operation}"))
    return fixture


def instruction(arch, operation, bits):
    if arch in ("x86_64", "amd64"):
        if operation == "sub":
            return r"\bv?psub" + {8: "b", 16: "w", 32: "d", 64: "q"}[bits] + r"\b"
        # Baseline SSE2 synthesizes the 8-, 32- and 64-bit products.
        return r"\bv?pmullw\b" if bits < 32 else r"\bv?pmul(udq|ld|lq)\b"
    if arch in ("aarch64", "arm64"):
        if operation == "mul" and bits == 64:
            return r"\bmul\s+x\d+,"  # NEON has no two-lane 64-bit multiply.
        shape = {8: "16b", 16: "8h", 32: "4s", 64: "2d"}[bits]
        return rf"\b{operation}\s+v\d+\.{shape}\b"
    raise ValueError(f"No instruction matcher for {arch}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", help="Cross-compile and inspect without executing")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    arch = args.target.split("-")[0] if args.target else platform.machine().lower()
    target = ["--target=" + args.target, "-ffreestanding"] if args.target else []
    output = args.output.resolve() if args.output else ROOT / "outputs" / "simd-native-probe" / arch
    output.mkdir(parents=True, exist_ok=True)
    flags = ["clang", "-O2", "-std=c11", "-Werror"]
    for operation in ("sub", "mul"):
        fixture = fixture_for(output, operation)
        for mode in ("scalar", "vector"):
            source = output / f"{operation}-{mode}.c"
            source.write_text(emit((), fixture=fixture, simd_int=mode == "vector"))
            obj = source.with_suffix(".o")
            execute([*flags, *target, "-c", str(source), "-o", str(obj)])
            asm = execute(["llvm-objdump", "-d", "--no-show-raw-insn", str(obj)])
            source.with_suffix(".asm").write_text(asm)
            counts = {}
            for ty, bits in LANES.items():
                match = re.search(rf"(?m)^\s*[0-9a-f]+ <_?probe_{ty}>:\n((?:\s*[0-9a-f]+:.*\n)+)", asm)
                if not match:
                    raise RuntimeError(f"Missing probe_{ty}")
                if mode == "vector" and not re.search(instruction(arch, operation, bits), match[1]):
                    raise RuntimeError(f"Missing {operation} instruction for {ty}")
                counts[ty] = sum("nop" not in line for line in match[1].splitlines())
            print(operation, mode, counts)
            if not args.target:
                exe = output / f"{operation}-{mode}-ubsan"
                execute([*flags, "-fsanitize=undefined", "-fno-sanitize-recover=all",
                         "-DPROBE_WRAPPING_" + operation.upper(), str(source), str(HERE / "harness.c"), "-o", str(exe)])
                print(execute([str(exe)]).strip())


if __name__ == "__main__":
    main()
