"""Verify native subtraction and multiplication in every integer specialization."""
import argparse
import json
from pathlib import Path
import platform
import re
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT))

from tools.checks.simd_native_probe.run import LANES, emit_backend, emit_wrappers, execute


OPERATIONS = ("sub", "mul")
X86 = ("x86_64", "amd64")
ARM64 = ("aarch64", "arm64")
SPECIALIZATION_FLAGS = ("-fno-inline", "-fno-vectorize", "-fno-slp-vectorize")
SANITIZER_FLAGS = ("-fsanitize=undefined", "-fno-sanitize-recover=all")

FUNCTIONS = re.compile(r"(?m)^[ \t]*[0-9a-f]+ <_?([^>]+)>:\n"
                       r"((?:[ \t]*[0-9a-f]+:.*\n)+)")


def fixture_for(output, operation):
    # Retain the same export names and wrappers for the independent C oracle.
    template = (HERE / "integer.crk").read_text()
    fixture = output / f"{operation}.crk"
    fixture.write_text('import "core:simd_int"\n' +
                       template.replace("simd.wrapping_add", f"simd_int.wrapping_{operation}"))
    return fixture


def instruction(arch, operation, bits):
    if arch in X86:
        if operation == "sub":
            return r"\bv?psub" + {8: "b", 16: "w", 32: "d", 64: "q"}[bits] + r"\b"
        # Baseline SSE2 synthesizes the 8-, 32- and 64-bit products.
        return r"\bv?pmullw\b" if bits < 32 else r"\bv?pmul(udq|ld|lq)\b"
    if arch in ARM64:
        if operation == "mul" and bits == 64:
            return r"\bmul\s+x\d+,"  # NEON has no two-lane 64-bit multiply.
        shape = {8: "16b", 16: "8h", 32: "4s", 64: "2d"}[bits]
        return rf"\b{operation}\s+v\d+\.{shape}\b"
    raise ValueError(f"No instruction matcher for {arch}")


def specialization_symbols(backend, operation):
    symbols = {}
    for fn in backend.ir.functions.values():
        if not re.fullmatch(rf"m[0-9]+__wrapping_{operation}__ct_[0-9]+", fn.value):
            continue
        vector = fn.attrs["return"]
        ty = backend.ir.records[vector.name].attrs["simd_shape"].elem.name
        if ty in symbols:
            raise RuntimeError(f"Duplicate wrapping_{operation} specialization for {ty}")
        symbols[ty] = backend.function_symbols[fn.value]
    if symbols.keys() != LANES.keys():
        raise RuntimeError(f"Incomplete wrapping_{operation} specializations: {sorted(symbols)}")
    return symbols


def instructions(bodies, symbol):
    body = bodies.get(symbol)
    if body is None:
        raise RuntimeError(f"Missing function {symbol}")
    return [line.split(":", 1)[1].strip() for line in body.splitlines() if not re.search(r"\bnop", line)]


def check_specializations(asm, symbols, arch, operation, enabled):
    """Distinguish packed arithmetic from AArch64's scalar 64-bit multiply."""
    bodies = dict(FUNCTIONS.findall(asm))
    if arch in X86:
        packed_pattern = r"^v?p(?:sub|mul)\w*\b"
    else:
        packed_pattern = r"^(?:sub|mul)\s+v\d+\."
    report = {}
    for ty, symbol in symbols.items():
        lines = instructions(bodies, symbol)
        bits = LANES[ty]
        expected = instruction(arch, operation, bits)
        packed = [line for line in lines if re.search(packed_pattern, line)]
        matched = [line for line in lines if re.search(expected, line)]
        fallback = arch in ARM64 and operation == "mul" and bits == 64
        if enabled and fallback and len(matched) != 2:
            raise RuntimeError(f"Expected two scalar multiplies in {ty} ({symbol}), got {matched}")
        if (not enabled or fallback) and packed:
            raise RuntimeError(f"Unexpected packed {operation} in {ty} ({symbol}): {packed}")
        if enabled and not fallback and not matched:
            raise RuntimeError(f"Missing packed {operation} in {ty} ({symbol})")
        report[ty] = {
            "symbol": symbol,
            "instructions": len(lines),
            "packed": packed,
            "scalar_fallback": matched if enabled and fallback else [],
        }
    return report


def inspect_object(flags, source, obj):
    execute(["clang", *flags, "-c", str(source), "-o", str(obj)])
    asm = execute(["llvm-objdump", "-d", "--no-show-raw-insn", str(obj)])
    obj.with_suffix(".asm").write_text(asm)
    return asm


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", help="Cross-compile and inspect without executing")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    arch = args.target.split("-")[0] if args.target else platform.machine().lower()
    if arch not in X86 + ARM64:
        parser.error("Expected x86-64 or AArch64")
    target = ["--target=" + args.target, "-ffreestanding"] if args.target else []
    output = args.output.resolve() if args.output else ROOT / "outputs" / "simd-native-probe" / arch
    output.mkdir(parents=True, exist_ok=True)
    flags = ["-O2", "-std=c11", "-Werror", "-march=" + ("x86-64" if arch in X86 else "armv8-a")]
    report = {"compiler": execute(["clang", "--version"]).splitlines()[0],
              "target": args.target or arch, "operations": {}}
    report_path = output / "arithmetic-report.json"
    report_path.unlink(missing_ok=True)
    for operation in OPERATIONS:
        fixture = fixture_for(output, operation)
        modes = report["operations"][operation] = {}
        runtime_objects = []
        harness_flags = ["-DPROBE_WRAPPING_" + operation.upper()]
        for mode in ("scalar", "vector"):
            stem = f"{operation}-{mode}"
            enabled = mode == "vector"
            source, backend = emit_backend((), fixture=fixture, simd_int=enabled)
            path = output / f"{stem}.c"
            path.write_text(emit_wrappers(source, backend))
            asm = inspect_object([*flags, *target], path, path.with_suffix(".o"))
            bodies = dict(FUNCTIONS.findall(asm))
            counts = {}
            for ty, bits in LANES.items():
                lines = instructions(bodies, f"probe_{ty}")
                if enabled and not any(re.search(instruction(arch, operation, bits), line) for line in lines):
                    raise RuntimeError(f"Missing {operation} instruction for probe_{ty}")
                counts[ty] = len(lines)
            print(operation, mode, counts)

            # Link both independently emitted modes in one differential binary.
            # Only the public names need renaming. Internal functions are static.
            path = output / f"{stem}-specializations.c"
            path.write_text(source)
            mode_flags = [f"-Dadd_{ty}=vector_add_{ty}" for ty in LANES] if enabled else []
            isolated_flags = [*flags, *SPECIALIZATION_FLAGS, *mode_flags]
            asm = inspect_object([*isolated_flags, *target], path, path.with_suffix(".o"))
            specializations = check_specializations(asm, specialization_symbols(backend, operation),
                                                     arch, operation, enabled)
            modes[mode] = {"wrappers": counts, "specializations": specializations}

            if not args.target:
                wrapper_source = output / f"{stem}.c"
                exe = output / f"{stem}-ubsan"
                execute(["clang", *flags, *SANITIZER_FLAGS, *harness_flags,
                         str(wrapper_source), str(HERE / "harness.c"), "-o", str(exe)])
                modes[mode]["runtime"] = execute([str(exe)]).strip()
                print(modes[mode]["runtime"])
                obj = output / f"{stem}-specializations-ubsan.o"
                execute(["clang", *isolated_flags, *SANITIZER_FLAGS,
                         "-c", str(path), "-o", str(obj)])
                runtime_objects.append(str(obj))
        if not args.target:
            exe = output / f"{operation}-differential-ubsan"
            execute(["clang", *flags, *SANITIZER_FLAGS, *harness_flags, "-DPROBE_DIFFERENTIAL",
                     *runtime_objects, str(HERE / "harness.c"), "-o", str(exe)])
            modes["differential"] = execute([str(exe)]).strip()
            print(modes["differential"])
    report_path.write_text(json.dumps(report, indent=2) + "\n")


if __name__ == "__main__":
    main()
