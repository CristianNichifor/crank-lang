"""--wasi builds: WASI preview 1 imports only, _start, and native-equal output."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from check_wasi import STDIN, wasi_command  # noqa: E402
from crank_lang.backends.c.native_build import host_target  # noqa: E402
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend  # noqa: E402
from crank_lang.backends.direct_wasm.direct_wasm_io import IMPORTS  # noqa: E402
from crank_lang.backends.direct_wasm.wasi_files import import_wasi_files  # noqa: E402
from crank_lang.backends.direct_wasm.wasi_os import import_wasi_os  # noqa: E402
from crank_lang.backends.shared.wasi_target import (SERVED, WASI_MODULE, install_wasi_imports, install_wasi_io,  # noqa: E402
                                                    wasm_imports)
from crank_lang.frontend.modules import compile_path  # noqa: E402


def build(source, out, *extra):
    return subprocess.run([sys.executable, str(ROOT / "crank"), "build", str(source), "-o", str(out), *extra],
                          capture_output=True, text=True, timeout=180)


class WasiTarget(unittest.TestCase):
    def test_word_count_matches_native_on_both_wasm_backends(self):
        example = ROOT / "examples" / "word-count.crk"
        with tempfile.TemporaryDirectory() as scratch:
            scratch = Path(scratch)
            self.assertEqual(build(example, scratch / "native", "--target", "native").returncode, 0)
            native = subprocess.run([str(scratch / "native" / host_target().program_name)], input=STDIN, capture_output=True, timeout=60)
            self.assertEqual(native.returncode, 0, native.stderr)
            for backend in ("clang", "direct"):
                with self.subTest(backend=backend):
                    out = scratch / backend
                    result = build(example, out, "--target", "wasm", "--wasi", "--wasm-backend", backend)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    binary = (out / "module.wasm").read_bytes()
                    self.assertTrue(wasm_imports(binary))
                    self.assertEqual({module for module, _ in wasm_imports(binary)}, {WASI_MODULE})
                    self.assertIn(b"_start", binary)
                    run = subprocess.run(wasi_command(out / "module.wasm"), input=STDIN, capture_output=True)
                    self.assertEqual((run.returncode, run.stdout), (native.returncode, native.stdout))

    def test_direct_float_print_preserves_json_formatting_of_both_widths(self):
        # The implicit f64 print helper shares its formatter with explicit JSON calls.
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "mixed.crk"
            source.write_text('''import "core:json_number"

fn main() {
    mut out = [24]u8 { repeat 0 }
    let a = json_number.write_f32(1.25, mut out) catch 0
    assert(out[0..a] == "1.25")
    let b = json_number.write_f64(0.125, mut out) catch 0
    assert(out[0..b] == "0.125")
    print(1.25, a, b)
}
''')
            out = Path(folder) / "out"
            result = build(source, out, "--target", "wasm", "--wasi", "--wasm-backend", "direct")
            self.assertEqual(result.returncode, 0, result.stderr)
            run = subprocess.run(wasi_command(out / "module.wasm"), capture_output=True, timeout=30)
            self.assertEqual((run.returncode, run.stdout), (0, b"1.25 4 5\n"), run.stderr)

    def test_float_output_matches_native_on_both_wasm_backends(self):
        with tempfile.TemporaryDirectory() as scratch:
            scratch = Path(scratch)
            source = scratch / "f.crk"
            source.write_text("fn main() {\n    let x: f32 = 0.1\n"
                              "    print(1.5, 0.1 + 0.2, 1e300, -0.0, x, 5e-324, 123456.789)\n}\n")
            self.assertEqual(build(source, scratch / "native", "--target", "native").returncode, 0)
            native = subprocess.run([str(scratch / "native" / host_target().program_name)], capture_output=True, timeout=60)
            self.assertEqual(native.returncode, 0, native.stderr)
            for backend in ("clang", "direct"):
                with self.subTest(backend=backend):
                    result = build(source, scratch / backend, "--target", "wasm", "--wasi", "--wasm-backend", backend)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    binary = (scratch / backend / "module.wasm").read_bytes()
                    self.assertEqual({module for module, _ in wasm_imports(binary)}, {WASI_MODULE})
                    run = subprocess.run(wasi_command(scratch / backend / "module.wasm"), capture_output=True)
                    self.assertEqual((run.returncode, run.stdout), (native.returncode, native.stdout))

    def test_standard_error_matches_native_on_both_wasm_backends(self):
        source = ROOT / "tests" / "fixtures" / "host-streams.crk"
        with tempfile.TemporaryDirectory() as scratch:
            scratch = Path(scratch)
            for backend in ("clang", "direct"):
                with self.subTest(backend=backend):
                    out = scratch / backend
                    result = build(source, out, "--target", "wasm", "--wasi", "--wasm-backend", backend)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual({module for module, _ in wasm_imports((out / "module.wasm").read_bytes())}, {WASI_MODULE})
                    run = subprocess.run(wasi_command(out / "module.wasm"), input=b"a\x00b", capture_output=True)
                    self.assertEqual((run.returncode, run.stdout), (0, b"a\x00bout\n"))
                    self.assertTrue(run.stderr.endswith(b"err\n"), run.stderr)  # node:wasi warns first

    def test_direct_without_float_output_leaves_the_formatter_out(self):
        with tempfile.TemporaryDirectory() as scratch:
            source = Path(scratch) / "i.crk"
            source.write_text("fn main() {\n    print(15)\n}\n")
            result = build(source, Path(scratch) / "direct", "--target", "wasm", "--wasi", "--wasm-backend", "direct")
            self.assertEqual(result.returncode, 0, result.stderr)
            ir = (Path(scratch) / "direct" / "module.ir.json").read_text()
            self.assertNotIn("append_f64_bits", ir)

    def test_plain_wasm_float_output_needs_no_host_formatter(self):
        with tempfile.TemporaryDirectory() as scratch:
            source = Path(scratch) / "f.crk"
            source.write_text("fn main() {\n    let x: f32 = 0.1\n    print(1.5, x)\n}\n")
            for backend in ("clang", "direct"):
                with self.subTest(backend=backend):
                    out = Path(scratch) / backend
                    result = build(source, out, "--target", "wasm", "--wasm-backend", backend)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(wasm_imports((out / "module.wasm").read_bytes()), [("env", "write")])

    def test_the_clock_and_tasks_run_on_both_wasm_backends(self):
        clock = """import "core:host" as core_host
fn main(host: core_host.Host) -> i32 {
    let clock = time.monotonic(host)
    let first = time.now(clock)
    mut last = first
    mut reads = 0
    while last == first and reads < 1000000 { last = time.now(clock) reads += 1 }
    print(time.as_nanos(last - first) > 0, last > first)
    return 0
}
"""
        with tempfile.TemporaryDirectory() as scratch:
            scratch = Path(scratch)
            (scratch / "clock.crk").write_text(clock)
            programs = {scratch / "clock.crk": b"true true\n"}
            for name in ("task-deadline", "task-deadline-live", "task-errors", "time-wall-sleep"):
                source = ROOT / "tests" / "pass" / f"{name}.crk"
                self.assertEqual(build(source, scratch / name, "--target", "native").returncode, 0)
                native = subprocess.run([scratch / name / host_target().program_name], capture_output=True, timeout=60)
                self.assertEqual(native.returncode, 0, native.stderr)
                programs[source] = native.stdout
            for source, expected in programs.items():
                for backend in ("clang", "direct"):
                    with self.subTest(source=source.stem, backend=backend):
                        out = scratch / backend / source.stem
                        result = build(source, out, "--target", "wasm", "--wasi", "--wasm-backend", backend)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        imports = wasm_imports((out / "module.wasm").read_bytes())
                        self.assertEqual({module for module, _ in imports}, {WASI_MODULE})
                        self.assertIn((WASI_MODULE, "clock_time_get"), imports)
                        run = subprocess.run(wasi_command(out / "module.wasm"), capture_output=True)
                        self.assertEqual((run.returncode, run.stdout), (0, expected), run.stderr)

    def test_a_host_without_a_clock_traps(self):
        # Every WASI call fails with ENOSYS, so only the clock can end this program.
        host = """import { readFile } from "node:fs/promises";
const module = await WebAssembly.compile(await readFile(process.argv[1]));
const missing = new Proxy({}, { get: () => () => 52 });
const instance = await WebAssembly.instantiate(module, { wasi_snapshot_preview1: missing });
try { instance.exports.uni_run(); console.log("returned"); }
catch (error) { console.log(error instanceof WebAssembly.RuntimeError ? error.message : error); }
"""
        with tempfile.TemporaryDirectory() as scratch:
            source = Path(scratch) / "clock.crk"
            source.write_text("""import "core:host" as core_host
fn main(host: core_host.Host) -> i32 {
    let clock = time.monotonic(host)
    let start = time.now(clock)
    return time.as_nanos(time.now(clock) - start) as i32
}
""")
            for backend in ("clang", "direct"):
                with self.subTest(backend=backend):
                    out = Path(scratch) / backend
                    result = build(source, out, "--target", "wasm", "--release", "--wasi", "--wasm-backend", backend)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    run = subprocess.run(["node", "--input-type=module", "-e", host, str(out / "module.wasm")],
                                         capture_output=True, text=True, timeout=60)
                    self.assertEqual(run.stdout, "unreachable\n", run.stderr)

    def test_a_program_without_the_clock_does_not_import_it(self):
        with tempfile.TemporaryDirectory() as scratch:
            source = Path(scratch) / "i.crk"
            source.write_text("fn main() {\n    print(15)\n}\n")
            for backend in ("clang", "direct"):
                with self.subTest(backend=backend):
                    out = Path(scratch) / backend
                    self.assertEqual(build(source, out, "--target", "wasm", "--wasi", "--wasm-backend", backend).returncode, 0)
                    self.assertNotIn((WASI_MODULE, "clock_time_get"), wasm_imports((out / "module.wasm").read_bytes()))

    def test_every_host_function_is_served_or_refused(self):
        with tempfile.TemporaryDirectory() as scratch:
            source = Path(scratch) / "main.crk"
            source.write_text("fn main() {}\n")
            for name in sorted(IMPORTS.keys() - {"number"}):  # floats print through core/format_float
                with self.subTest(name=name):
                    backend = DirectWasmBackend(compile_path(source)[1], wasi=True)
                    install_wasi_imports(backend)
                    import_wasi_os(backend, {name} & {"args", "env"})
                    import_wasi_files(backend, {name})
                    main = backend.ir.functions["main"]
                    if name in SERVED:
                        served = install_wasi_io(backend, {name}, main)
                        self.assertTrue(name in served or name in {"args", "env"})
                    else:
                        with self.assertRaisesRegex(ValueError, f"E215 .*env.{name}"): install_wasi_io(backend, {name}, main)

    def test_wasi_requires_wasm_target(self):
        with tempfile.TemporaryDirectory() as scratch:
            result = build(ROOT / "examples" / "word-count.crk", Path(scratch), "--wasi")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("E214", result.stderr)


if __name__ == "__main__":
    unittest.main()
