"""One checked release build with bounded, repeatable native process samples."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.tooling.bench import _sample, measure

ROOT = Path(__file__).resolve().parents[1]


class BenchTests(unittest.TestCase):
    def cli(self, cwd, *args, ok=True):
        child = subprocess.run([sys.executable, ROOT / "crank", "bench", *args, "--json"],
                               cwd=cwd, capture_output=True, text=True, timeout=100)
        self.assertEqual(child.returncode, 0 if ok else 1, child)
        data = json.loads(child.stdout)
        self.assertEqual(data["ok"], ok)
        return data

    def test_project_and_explicit_entry(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "crank.toml").write_text('[permissions]\nproject = ["output"]\n')
            (root / "main.crk").write_text('fn main() { print(42) }\n')
            nested = root / "src"
            nested.mkdir()
            result = self.cli(nested, "--repeat", "3")
            self.assertEqual(len(result["samples_ns"]), 3)
            self.assertEqual(result["min_ns"], min(result["samples_ns"]))
            self.assertGreater(result["min_ns"], 0)
            self.assertIn(result["stdout_sha256"], [sha256(data).hexdigest() for data in (b"42\n", b"42\r\n")])
            (nested / "other.crk").write_text('fn main() -> i32 { return 7 }\n')
            self.assertIn("status 7", self.cli(nested, "other.crk", "--repeat", "1", ok=False)["diagnostics"][0])

    def test_project_profile_and_cli_precedence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "src"
            source.mkdir()
            manifest = root / "crank.toml"
            manifest.write_text('[build]\nentry = "src/start.crk"\nprofile = "freestanding"\n'
                                '[target.native]\nprofile = "bounded"\nmemory-limit = "64KiB"\n')
            (root / "main.crk").write_text('fn main() -> i32 { return 7 }\n')
            (source / "start.crk").write_text('fn main() {}\n')
            result = self.cli(source, "--repeat", "1")
            self.assertEqual((result["profile"], result["memory_limit"]), ("bounded", 65536))
            result = self.cli(root, "src/start.crk", "--repeat", "1", "--profile", "hosted",
                              "--memory-limit", "32768")
            self.assertEqual((result["profile"], result["memory_limit"]), ("hosted", 32768))
            manifest.write_text('[build]\nprofile = "freestanding"\n')
            error = self.cli(root, "--repeat", "1", ok=False)
            self.assertIn("hosted or bounded", error["diagnostics"][0])

    def test_limits_and_grants(self):
        for count in ("0", "101"):
            self.assertIn("--repeat", self.cli(ROOT, "--repeat", count, ok=False)["diagnostics"][0])
        result = self.cli(ROOT, "tests/fixtures/stream-net.crk", "--repeat", "1", ok=False)
        self.assertIn("network", result["diagnostics"][0])

    def test_timeout_terminates_guest(self):
        with ThreadPoolExecutor(max_workers=3) as readers:
            with self.assertRaisesRegex(ValueError, "exceeded"):
                _sample([sys.executable, "-c", "import time; time.sleep(20)"], readers, timeout=0.1)

    def test_output_limits_and_identity(self):
        with patch("crank_lang.tooling.bench.LIMIT", 20):
            with self.assertRaisesRegex(ValueError, "exceeds"):
                measure([sys.executable, "-c", "print('a'*500000)"], 1)
        with patch("crank_lang.tooling.bench._sample", side_effect=[(1, (b'a', b'')), (2, (b'a', b'b'))]):
            with self.assertRaisesRegex(ValueError, "run 2"):
                measure(["unused"], 2)
