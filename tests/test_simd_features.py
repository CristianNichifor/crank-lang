"""Wasm feature metadata follows the published binary, independently of build facts."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import build as clang_build
from crank_lang.backends.c.native_build import digest_file
from crank_lang.backends.direct_wasm.direct_wasm import build
from crank_lang.frontend.modules import compile_path


SOURCE = '''import "base:simd"

export extern "C" fn lane(x: i32) -> i32 {
    return simd.extract(simd.splat(i32, 4, x), 3)
}

export extern "C" fn real(x: f64) -> f64 {
    return simd.extract(simd.splat(f64, 2, x), 1)
}
'''


class WasmFeatureTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.output = root / "out"
        self.features = self.output / "module.features.json"
        self.binary = self.output / "module.wasm"
        self.source = root / "main.crk"
        self.source.write_text(SOURCE)
        _, self.checker, diagnostics, _ = compile_path(self.source)
        self.assertEqual(diagnostics, [])

    def test_requirements_track_emission_and_build_digests(self):
        baseline, exports = build(self.checker, self.output, build_facts=True, wasm_simd=False)
        self.assertFalse(self.features.exists())
        original = {path: path.read_bytes() for path in baseline}
        for options in ({}, {"experimental_simd": True},
                        {"experimental_float_v128": True, "wasm_memory_pages": 4}):
            with self.subTest(options=options):
                artifacts, manifest = build(self.checker, self.output, build_facts=True, **options)
                self.assertEqual(exports, manifest)
                self.assertEqual(json.loads((self.output / "module.json").read_text()), exports)
                self.assertIn(b"target_features", self.binary.read_bytes())
                self.assertIn(self.features, artifacts)
                self.assertEqual(json.loads(self.features.read_text()), {"required": ["simd128"]})
                facts = json.loads((self.output / "build.json").read_text())
                self.assertTrue(facts["wasm"]["simd128"])
                self.assertEqual(facts["outputs"][self.features.name], digest_file(self.features))
                restored, _ = build(self.checker, self.output, build_facts=True, wasm_simd=False)
                self.assertFalse(self.features.exists())
                self.assertEqual({path: path.read_bytes() for path in restored}, original)

    def test_cli_build_default_and_scalar_override(self):
        crank = Path(__file__).resolve().parents[1] / "crank"
        command = [sys.executable, crank, "build", self.source, "--target", "wasm",
                   "--wasm-backend", "direct", "--release", "--reproduce-check", "-o", self.output]
        subprocess.run(command, check=True, capture_output=True, timeout=60)
        manifest = (self.output / "module.json").read_bytes()
        self.assertIn(b"target_features", self.binary.read_bytes())
        self.assertEqual(json.loads(self.features.read_text()), {"required": ["simd128"]})
        subprocess.run([*command, "--scalar"], check=True, capture_output=True, timeout=60)
        self.assertEqual((self.output / "module.json").read_bytes(), manifest)
        self.assertNotIn(b"target_features", self.binary.read_bytes())
        self.assertFalse(self.features.exists())

    def test_unreachable_operations_clear_previous_requirements(self):
        artifacts, _ = build(self.checker, self.output, experimental_simd=True)
        self.assertIn(self.features, artifacts)
        self.assertTrue(self.features.is_file())
        self.source.write_text(SOURCE.replace('export extern "C" fn', 'fn') + 'fn main() {}\n')
        _, checker, diagnostics, _ = compile_path(self.source)
        self.assertEqual(diagnostics, [])
        artifacts, _ = build(checker, self.output, experimental_simd=True, experimental_float_v128=True)
        self.assertNotIn(self.features, artifacts)
        self.assertFalse(self.features.exists())
        self.assertNotIn(b"target_features", self.binary.read_bytes())

    def test_failed_feature_publication_keeps_previous_scalar_binary(self):
        build(self.checker, self.output, wasm_simd=False)
        previous = self.binary.read_bytes()
        self.features.mkdir()
        with self.assertRaises(OSError):
            build(self.checker, self.output, experimental_simd=True)
        self.assertEqual(self.binary.read_bytes(), previous)

    def test_failed_binary_replace_keeps_previous_requirements(self):
        replace = Path.replace

        def refuse_binary(source, target):
            if target == self.binary:
                raise PermissionError("module in use")
            return replace(source, target)

        for previous in (False, True):
            with self.subTest(previous=previous):
                build(self.checker, self.output, experimental_simd=previous)
                original = self.binary.read_bytes()
                with patch.object(Path, "replace", refuse_binary), self.assertRaisesRegex(
                        PermissionError, "module in use"):
                    build(self.checker, self.output, experimental_float_v128=True)
                self.assertEqual(self.binary.read_bytes(), original)
                self.assertEqual(self.features.exists(), previous)

    def test_later_manifest_failure_does_not_leave_scalar_module_marked(self):
        build(self.checker, self.output, experimental_simd=True)
        manifest = self.output / "module.json"
        manifest.unlink()
        manifest.mkdir()
        with self.assertRaises(OSError):
            build(self.checker, self.output, wasm_simd=False)
        self.assertNotIn(b"target_features", self.binary.read_bytes())
        self.assertFalse(self.features.exists())

    @unittest.skipUnless(shutil.which("clang"), "Clang required")
    def test_clang_clears_requirements_only_when_replacing_wasm(self):
        build(self.checker, self.output, experimental_simd=True)
        previous = self.binary.read_bytes()
        clang_build(self.checker, self.output, target="native", emit="c")
        self.assertEqual(self.binary.read_bytes(), previous)
        self.assertTrue(self.features.is_file())
        artifacts, _ = clang_build(self.checker, self.output, target="wasm", build_facts=True)
        self.assertIn(self.binary, artifacts)
        self.assertNotEqual(self.binary.read_bytes(), previous)
        self.assertFalse(self.features.exists())
        facts = json.loads((self.output / "build.json").read_text())
        self.assertNotIn(self.features.name, facts["outputs"])


if __name__ == "__main__":
    unittest.main()
