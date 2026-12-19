"""Unchanged builds reuse the Wasm module and skip native relinks."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from crank_lang.backends.c.native_build import host_target  # noqa: E402


@unittest.skipUnless(shutil.which("clang") and shutil.which("wasm-ld"), "Clang and wasm-ld required")
class BuildArtifactReuseTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp(prefix="uni-artifact-reuse-")).resolve()
        self.addCleanup(shutil.rmtree, self.directory, ignore_errors=True)
        self.source = self.directory / "main.crk"
        self.output = self.directory / "out"
        self.program = self.output / host_target().program_name

    def build(self, *options):
        subprocess.run([sys.executable, str(ROOT / "crank"), "build", *options, str(self.source),
                        "-o", str(self.output)], check=True, capture_output=True, text=True, timeout=120)

    def run_program(self):
        return subprocess.run([str(self.program)], capture_output=True, timeout=10).returncode

    def test_unchanged_build_reuses_wasm_module(self):
        self.source.write_text("fn main()->i32{return 7}")
        self.build("--release")
        cache = sorted((self.output / ".native-cache" / "wasm-modules").iterdir())
        module = (self.output / "module.wasm").read_bytes()
        self.assertEqual(len(cache), 1)
        self.assertEqual(cache[0].read_bytes(), module)
        (self.output / "module.wasm").unlink()
        self.build("--release")
        self.assertEqual(sorted((self.output / ".native-cache" / "wasm-modules").iterdir()), cache)
        self.assertEqual((self.output / "module.wasm").read_bytes(), module)

    def test_changed_source_builds_a_new_wasm_module(self):
        self.source.write_text("fn main()->i32{return 7}")
        self.build()
        self.source.write_text("fn main()->i32{return 8}")
        self.build()
        self.assertEqual(len(list((self.output / ".native-cache" / "wasm-modules").iterdir())), 2)

    def test_replaced_native_output_is_linked_again(self):
        self.source.write_text("fn main()->i32{return 7}")
        self.build("--target", "native")
        receipts = self.output / ".native-cache"
        self.assertTrue((receipts / f"link-{self.program.name}.json").is_file())
        self.assertTrue((receipts / "link-module.so.json").is_file())
        program = self.program.read_bytes()
        self.program.write_bytes(b"replaced")
        self.build("--target", "native")
        self.assertEqual(self.program.read_bytes(), program)
        self.assertEqual(self.run_program(), 7)


if __name__ == "__main__":
    unittest.main()
