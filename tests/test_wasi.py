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
from crank_lang.backends.shared.wasi_target import WASI_MODULE, wasm_imports  # noqa: E402


def build(source, out, *extra):
    return subprocess.run([sys.executable, str(ROOT / "crank"), "build", str(source), "-o", str(out), *extra],
                          capture_output=True, text=True, timeout=180)


class WasiTarget(unittest.TestCase):
    def test_word_count_matches_native_on_both_wasm_backends(self):
        example = ROOT / "examples" / "word-count.crk"
        with tempfile.TemporaryDirectory() as scratch:
            scratch = Path(scratch)
            self.assertEqual(build(example, scratch / "native", "--target", "native").returncode, 0)
            native = subprocess.run([str(scratch / "native" / "program")], input=STDIN, capture_output=True)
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

    def test_float_output_matches_native_on_both_wasm_backends(self):
        with tempfile.TemporaryDirectory() as scratch:
            scratch = Path(scratch)
            source = scratch / "f.crk"
            source.write_text("fn main() {\n    let x: f32 = 0.1\n"
                              "    print(1.5, 0.1 + 0.2, 1e300, -0.0, x, 5e-324, 123456.789)\n}\n")
            self.assertEqual(build(source, scratch / "native", "--target", "native").returncode, 0)
            native = subprocess.run([str(scratch / "native" / "program")], capture_output=True)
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

    def test_wasi_requires_wasm_target(self):
        with tempfile.TemporaryDirectory() as scratch:
            result = build(ROOT / "examples" / "word-count.crk", Path(scratch), "--wasi")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("E214", result.stderr)


if __name__ == "__main__":
    unittest.main()
