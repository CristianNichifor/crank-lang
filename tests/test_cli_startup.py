"""Common CLI paths should import only the stages they use."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
PROBE = """
import runpy, sys
try:
    runpy.run_path('crank', run_name='__main__')
finally:
    print(*sorted(name for name in sys.modules if name.startswith('crank_lang.')), sep='\\n', file=sys.stderr)
"""


class StartupTests(unittest.TestCase):
    def modules(self, *args):
        process = subprocess.run([sys.executable, "-c", PROBE, *args], cwd=ROOT, capture_output=True,
                                 text=True, timeout=30)
        self.assertEqual(process.returncode, 0, process.stderr)
        return set(process.stderr.splitlines())

    def test_help_needs_no_compiler(self):
        for args in (("--help",), ("build", "--help")):
            with self.subTest(args=args):
                modules = self.modules(*args)
                self.assertNotIn("crank_lang.frontend.frontend", modules)
                self.assertNotIn("crank_lang.ir.ir", modules)

    def test_formatter_does_not_need_lowering(self):
        modules = self.modules("fmt", "--check", "examples/numeric.crk")
        self.assertIn("crank_lang.tooling.source_formatter", modules)
        self.assertNotIn("crank_lang.ir.ir", modules)

    def test_check_lowers_without_loading_the_interpreter(self):
        modules = self.modules("check", "examples/numeric.crk")
        self.assertIn("crank_lang.ir.ir", modules)
        self.assertNotIn("crank_lang.interpreter.runtime", modules)

    def test_native_emission_does_not_load_the_wasm_emitter(self):
        # --emit c stops before the C compiler, so the probe needs no toolchain.
        with tempfile.TemporaryDirectory() as folder:
            modules = self.modules("build", "examples/numeric.crk", "--target", "native", "--emit", "c",
                                   "-o", folder)
            self.assertTrue((Path(folder) / "module.c").is_file())
        self.assertIn("crank_lang.backends.c.backend", modules)
        self.assertIn("crank_lang.backends.shared.place_addresses", modules)
        self.assertNotIn("crank_lang.backends.direct_wasm.direct_wasm", modules)
        self.assertNotIn("crank_lang.backends.direct_wasm.direct_wasm_memory", modules)

    def test_both_emitters_share_the_address_walks(self):
        from crank_lang.backends.direct_wasm import direct_wasm_memory
        from crank_lang.backends.shared import place_addresses
        for name in ("address_taken_bindings", "stable_view_bindings"):
            with self.subTest(name=name):
                self.assertIs(getattr(direct_wasm_memory, name), getattr(place_addresses, name))
