"""Verify native narrow integer equality and inspect static Clang codegen."""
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
from crank_lang.integer_types import INTEGER_TYPES
from tools.checks.simd_native_probe.run import execute


SHAPES = tuple(row.name for row in INTEGER_TYPES.values() if row.bits in (8, 16))


def emit(checker, enabled):
    backend = CBackend(checker, profile="freestanding", experimental_narrow_compare=enabled)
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
    args = parser.parse_args()
    arch = args.target.split("-")[0] if args.target else platform.machine().lower()
    if arch in ("x86_64", "amd64"):
        compare = r"\bv?pcmpeq[bw]\b"
    elif arch in ("arm64", "aarch64"):
        compare = r"\bcmeq\s+v\d+\.(16b|8h)\b"
    else:
        parser.error("Expected x86-64 or arm64")
    output = ROOT / "outputs" / "simd-native-probe" / arch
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
            if not match or (mode == "vector" and not re.search(compare, match[1])):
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
