"""Manifest entry and profile selection for file and project commands."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.tooling.project_entry import project_entry, build_defaults

CRANK = Path(__file__).resolve().parents[1] / "crank"


class BuildDefaultsTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.config = self.root / "crank.toml"
        self.src = self.root / "src"
        self.src.mkdir()
        self.file = self.src / "app.crk"
        self.file.write_text('fn main() { print(42) }\n')
        self.config.write_text('[build]\nentry = "src/app.crk"\nprofile = "bounded"\n'
                               'memory-limit = "1MiB"\n[target.wasm]\nmemory-limit = "2MiB"\n')

    def cli(self, *args, status=0):
        proc = subprocess.run([sys.executable, CRANK, *args], cwd=self.src, capture_output=True,
                              text=True, timeout=60)
        self.assertEqual(proc.returncode, status, proc.stdout + proc.stderr)
        return proc.stdout if not status else proc.stdout + proc.stderr

    def test_build_uses_entry_and_target_and_explicit_limit_wins(self):
        self.assertEqual(project_entry(self.root), self.file)
        self.assertEqual(self.cli("run").strip(), "42")
        for options, size in (([], 2 << 20), (["app.crk", "--memory-limit", "64KiB"], 65536)):
            output = self.root / str(size)
            self.cli("build", *options, "--target", "wasm", "--wasm-backend", "direct", "-o", output)
            proof = json.loads((output / "module.profile.json").read_text())
            self.assertEqual(proof["profile"], "bounded")
            self.assertEqual(proof["memory_bound"]["bytes"], size)

    def test_common_and_combined_builds(self):
        self.assertEqual(build_defaults(self.file, "native"), ("bounded", 1 << 20))
        with self.assertRaisesRegex(ValueError, "Conflicting memory-limit"):
            build_defaults(self.file, "both")
        self.assertEqual(build_defaults(self.file, "both", memory_limit=23), ("bounded", 23))
        with self.config.open("a") as out:
            out.write('[target.both]\nprofile="hosted"\nmemory-limit="1KB"\n')
        self.assertEqual(build_defaults(self.file, "both"), ("hosted", 1000))
        self.config.unlink()
        self.assertEqual(build_defaults(self.file, "both"), ("hosted", None))

    def test_missing_bound_and_flag_override(self):
        self.config.write_text('[build]\nprofile="bounded"\n')
        self.assertIn("E810", self.cli("build", "app.crk", "--target", "wasm", status=1))
        self.assertEqual(build_defaults(self.file, "native", profile="hosted"), ("hosted", None))
        self.config.write_text('[target.wasm]\nprofile="freestanding"\n')
        self.assertEqual(build_defaults(self.file, "wasm"), ("freestanding", None))
        self.assertEqual(build_defaults(self.file, "native"), ("hosted", None))

    def test_bad_manifest_rejected_by_check_even_on_another_target(self):
        for text in ('[build]\nprofile="release"', '[build]\nentry="../lib.crk"',
                     '[target.wasm]\nmemory-limit=123', '[target.wasm]\nmemory-limit="123"',
                     '[target.unknown]\nprofile="hosted"', '[build]\nprofil="bounded"'):
            with self.subTest(text=text):
                self.config.write_text(text)
                self.assertIn("E414", self.cli("check", "app.crk", status=1))

    def test_nested_manifest_cannot_take_over_entry(self):
        (self.src / "crank.toml").write_text("")
        with self.assertRaisesRegex(ValueError, "regular file"):
            project_entry(self.root)
