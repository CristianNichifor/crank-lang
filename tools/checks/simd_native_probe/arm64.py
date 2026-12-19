"""Execute the inspected AArch64 SIMD objects under Linux user-mode QEMU."""
import argparse
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT))

from crank_lang.backends.c.backend import CBackend
from crank_lang.frontend.modules import compile_path
from tools.checks.simd_native_probe.arithmetic import instruction
from tools.checks.simd_native_probe.run import LANES


TARGET = "aarch64-linux-musl"
OUTPUT = ROOT / "outputs" / "simd-native-probe" / "arm64-execution"


def run(*args, **options):
    return subprocess.run(args, cwd=ROOT, timeout=180, check=True, text=True, **options)


def check_exports(path, operation):
    """Check the slice exports called by the oracle, beyond the ABI wrappers."""
    text = path.read_text()
    prefix = "compare" if operation == "compare" else "add"
    opcode = "cmeq" if operation == "compare" else operation
    for ty, bits in LANES.items():
        name = f"{prefix}_{ty}"
        match = re.search(rf"(?m)^\s*[0-9a-f]+ <{name}>:\n((?:\s*[0-9a-f]+:.*\n)+)", text)
        if not match or not re.search(instruction("aarch64", opcode, bits), match[1]):
            raise RuntimeError(f"Missing {opcode} in {name} ({path})")


def execute(qemu, obj, driver, flags=(), *, other_objects=()):
    # A missing assertion or an emulator that exits without running the
    # guest must never be reported as a successful oracle comparison.
    wrapper = obj.with_suffix(".driver.c")
    wrapper.write_text(f'''#ifdef NDEBUG
#error Assertions required
#endif
#include <stdio.h>
#define main check_results
#include "{driver.name}"
#undef main
int main(void) {{
    if (check_results() != 0) return 1;
    puts("guest checks passed");
    return 0;
}}
''')
    exe = obj.with_suffix(".elf")
    run("zig", "cc", "-target", TARGET, "-static", "-O2", "-UNDEBUG",
        "-fno-vectorize", "-fno-slp-vectorize", *flags, "-I", driver.parent,
        wrapper, obj, *other_objects, "-o", exe)
    guest = run(qemu, exe, stdout=subprocess.PIPE)
    if not guest.stdout.endswith("guest checks passed\n"):
        raise RuntimeError(f"No guest completion for {exe}")


def corners(qemu, enabled):
    fixture = HERE / "corners.crk"
    _, checker, diagnostics, _ = compile_path(fixture)
    if diagnostics:
        raise RuntimeError(diagnostics)
    backend = CBackend(checker, profile="freestanding", experimental_narrow_add=enabled,
                       experimental_add32=enabled, experimental_add64=enabled, experimental_simd_int=enabled,
                       experimental_narrow_compare=enabled, experimental_wide_compare=enabled)
    source, manifest = backend.generate()
    if ("vector_size(16)" in source) != enabled:
        raise RuntimeError("Unexpected SIMD mode in corner fixture")
    tests = [entry["symbol"] for entry in manifest.values() if "test_name" in entry]
    if not tests:
        raise RuntimeError("No corner cases emitted")
    path = OUTPUT / ("corners-vector.c" if enabled else "corners-scalar.c")
    path.write_text(source)
    obj = path.with_suffix(".o")
    run("clang", "--target=" + TARGET, "-ffreestanding", "-std=c11", "-O2", "-c", path, "-o", obj)
    driver = OUTPUT / "corners-main.c"
    driver.write_text("".join(f"extern void {name}(void);\n" for name in tests)
                      + "int main(void) {\n" + "".join(f"    {name}();\n" for name in tests)
                      + "    return 0;\n}\n")
    execute(qemu, obj, driver)


def check_float_ops(asm, vector):
    """Match packed instructions inside each unoptimized Crank specialization."""
    operations = {"add": "fadd", "sub": "fsub", "mul": "fmul", "div": "fdiv",
                  "square_root": "fsqrt", "abs": "and|fabs",
                  "select_less": "fcmgt", "min": "fcmgt", "max": "fcmgt"}
    if not vector and re.search(r"\bf(?:add|sub|mul|div|sqrt)\s+v[0-9]+\.(4s|2d),", asm):
        raise RuntimeError("Unexpected packed arithmetic in scalar build")
    # A packed compare elsewhere in the program cannot prove that a
    # particular select or extremum used a packed implementation.
    bodies = re.findall(r"(?m)^[0-9a-f]+ <u_function_core_simd_float_(\w+)_[0-9a-f]+>:\n"
                        r"((?:[ \t]*[0-9a-f]+:.*\n)+)", asm)
    for name, opcode in operations.items():
        functions = [body for operation, body in bodies if operation == name]
        if len(functions) != 2:
            raise RuntimeError(f"Expected two specializations for {name}, found {len(functions)}")
        found = []
        for body in functions:
            shapes = re.findall(rf"\b(?:{opcode})\s+v[0-9]+\.(4s|2d|16b),", body)
            blends = re.findall(r"\b(?:bsl|bit|bif)\s+v[0-9]+\.16b,", body)
            if not vector:
                if shapes or blends:
                    raise RuntimeError(f"Unexpected packed {name} in scalar build")
                continue
            if len(shapes) != 1:
                raise RuntimeError(f"Expected one packed {name} per specialization, got {shapes}")
            # AArch64 bitwise AND clears sign bits as a byte vector.
            if name == "abs":
                continue
            found.extend(shapes)
            if name in ("select_less", "min", "max"):
                # The second blend replaces unordered extrema with NaNs.
                if len(blends) != (1 if name == "select_less" else 2):
                    raise RuntimeError(f"Wrong blend count for {name} {shapes[0]}")
        if vector and name != "abs" and sorted(found) != ["2d", "4s"]:
            raise RuntimeError(f"Missing packed lane width for {name}, found {found}")


def floating_point(qemu):
    """Run IEEE corner cases from public scalar and vector builds."""
    fixture = ROOT / "tests/pass/simd-float.crk"
    run(sys.executable, ROOT / "crank", "test", fixture, "--backend", "all")
    driver = OUTPUT / "float-main.c"
    driver.write_text("extern int run_float_fixture(void);\n"
                      "int main(void) { return run_float_fixture(); }\n")
    passed = []
    for mode, flags in (("scalar", []), ("vector", ["--native-simd"])):
        folder = OUTPUT / ("float-" + mode)
        run(sys.executable, ROOT / "crank", "build", fixture, "--target", "native",
            "--native-artifact", "exe", *flags, "-o", folder)
        for level in ("-O0", "-O2"):
            obj = OUTPUT / f"float-{mode}{level}.o"
            run("zig", "cc", "-target", TARGET, "-std=c11", level, "-ffp-contract=off",
                "-fno-fast-math", "-fno-vectorize", "-fno-slp-vectorize",
                "-Dmain=run_float_fixture", "-c", folder / "module.c", "-o", obj)
            # Inspect before linking musl. Optimization can fold known inputs.
            if level == "-O0":
                asm = run("llvm-objdump", "-d", obj, stdout=subprocess.PIPE).stdout
                obj.with_suffix(".asm").write_text(asm)
                check_float_ops(asm, mode == "vector")
            execute(qemu, obj, driver, ["-fsanitize=undefined"])
            passed.append(f"{mode}{level}")
    return passed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--qemu", default=shutil.which("qemu-aarch64-static") or "qemu-aarch64")
    args = parser.parse_args()
    OUTPUT.mkdir(parents=True, exist_ok=True)
    report = OUTPUT / "execution.json"
    report.unlink(missing_ok=True)
    versions = {Path(tool).name: run(tool, flag, stdout=subprocess.PIPE).stdout.splitlines()[0]
                for tool, flag in (("clang", "--version"), ("zig", "version"), (args.qemu, "--version"))}
    run(sys.executable, ROOT / "crank", "test", HERE / "corners.crk", "--backend", "all")
    corners(args.qemu, False)
    corners(args.qemu, True)
    floats = floating_point(args.qemu)
    passed = []
    for script, operations, harness in (
            ("run", ("add",), "harness.c"),
            ("arithmetic", ("sub", "mul"), "harness.c"),
            ("compare", ("compare",), "compare.c"),
            ("masks", ("masks",), "masks.c")):
        folder = OUTPUT / script
        with (OUTPUT / f"{script}.log").open("w") as log:
            run(sys.executable, HERE / f"{script}.py", "--target", TARGET, "--output", folder, stdout=log)
        for op in operations:
            arithmetic = op in ("sub", "mul")
            flags = ["-DPROBE_WRAPPING_" + op.upper()] if arithmetic else []
            driver = HERE / harness
            for mode in ("scalar", "vector"):
                stem = f"{op}-{mode}" if arithmetic else mode
                if mode == "vector" and op != "masks":
                    check_exports(folder / f"{stem}.asm", op)
                execute(args.qemu, folder / f"{stem}.o", driver, flags)
                passed.append(f"{op}-{mode}")
                print(f"{op} {mode} passed")
            if arithmetic:
                scalar = folder / f"{op}-scalar-specializations.o"
                vector = folder / f"{op}-vector-specializations.o"
                execute(args.qemu, scalar, driver, [*flags, "-DPROBE_DIFFERENTIAL"],
                        other_objects=[vector])
                passed.append(f"{op}-differential")
                print(f"{op} differential passed")
    report.write_text(json.dumps({"target": TARGET, "versions": versions, "executed": passed, "float": floats,
                                  "corners": ["four backends", "scalar", "vector"]}, indent=2) + "\n")


if __name__ == "__main__":
    main()
