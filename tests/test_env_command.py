"""Inspect project settings through the launcher without compiling or writing."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


CRANK = Path(__file__).resolve().parents[1] / "crank"


class EnvCommandTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.src = self.root / "my project" / "src"
        self.src.mkdir(parents=True)
        self.config = self.src.parent / "crank.toml"
        self.entry = self.src / "app.crk"

    def snapshot(self):
        return {file: (file.stat().st_mtime_ns, file.read_bytes() if file.is_file() else None)
                for file in self.root.rglob("*")}

    def cli(self, *args, status=0):
        before = self.snapshot()
        # The launcher must still report settings without external build tools.
        env = dict(os.environ, PATH="")
        env.pop("PYTHONPATH", None)
        result = subprocess.run([sys.executable, CRANK, "env", *args], cwd=self.src, env=env,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(result.returncode, status, (result.stdout, result.stderr))
        self.assertNotIn("Traceback", result.stderr)
        return result

    def report(self, *args):
        data = json.loads(self.cli(*args, "--json").stdout)
        self.assertEqual(data["schema"], "crank.env")
        return data

    def project(self):
        # A broken outer manifest must not affect settings for the inner project.
        (self.root / "crank.toml").write_text("[broken")
        self.config.write_text('[build]\nentry = "src/app.crk"\nprofile = "bounded"\n'
                               'memory-limit = "1MiB"\n[target.wasm]\nmemory-limit = "2MiB"\n'
                               '[collections]\nshared = "vendor"\n')
        (self.src.parent / "vendor").mkdir()
        # This source cannot parse. Inspecting its settings must still work.
        self.entry.write_text("fn main(\n")

    def test_nearest_project_and_target_defaults(self):
        self.project()
        data = self.report("--target", "wasm")
        self.assertEqual(data["manifest"], str(self.config))
        self.assertEqual(data["entry"], str(self.entry))
        self.assertEqual(data["target"], "wasm")
        self.assertEqual(data["profile"], "bounded")
        self.assertEqual(data["memory_limit"], 2 << 20)
        self.assertIsNone(data["wasm_memory_pages"])
        self.assertEqual(data["sources"], {"entry": "build", "target": "flag", "profile": "build",
                                           "memory_limit": "target.wasm", "wasm_memory_pages": "default"})
        self.assertEqual(data["collections"]["shared"], str(self.src.parent / "vendor"))
        self.assertEqual(data["collections"]["project"], str(self.src.parent))

    def test_text_shows_project_and_native_settings(self):
        self.project()
        output = self.cli("--target", "native").stdout
        for expected in ("app.crk", "bounded", "native"):
            self.assertIn(expected, output)

    def test_explicit_overrides_resolve_from_current_directory(self):
        self.project()
        (self.src / "other.crk").write_text("")
        (self.src / "replacement").mkdir()
        data = self.report("other.crk", "--target", "both", "--memory-limit", "64KiB",
                           "--profile", "hosted", "--collection", "shared=replacement")
        self.assertEqual(data["entry"], str(self.src / "other.crk"))
        self.assertEqual(data["collections"]["shared"], str(self.src / "replacement"))
        self.assertEqual(data["profile"], "hosted")
        self.assertEqual(data["target"], "both")
        self.assertEqual(data["memory_limit"], 65536)
        self.assertEqual(data["sources"], {"entry": "flag", "profile": "flag", "target": "flag",
                                           "memory_limit": "flag", "wasm_memory_pages": "default"})

    def test_wasm_pages_suppress_manifest_byte_limit(self):
        self.project()
        data = self.report("--target", "wasm", "--profile", "hosted", "--wasm-memory-pages", "32")
        self.assertEqual(data["wasm_memory_pages"], 32)
        self.assertEqual(data["sources"]["wasm_memory_pages"], "flag")
        self.assertIsNone(data["memory_limit"])
        self.assertEqual(data["sources"]["memory_limit"], "default")

    def test_empty_directory_reports_defaults_and_toolchain(self):
        data = self.report()
        self.assertIsNone(data["manifest"])
        self.assertEqual(data["entry"], str(self.src / "main.crk"))
        self.assertEqual((data["target"], data["profile"]), ("both", "hosted"))
        self.assertIsNone(data["memory_limit"])
        self.assertIsNone(data["wasm_memory_pages"])
        self.assertEqual(set(data["sources"].values()), {"default"})
        self.assertEqual(data["toolchain"]["schema"], "crank.version")
        self.assertRegex(data["toolchain"]["compiler"], r"^crank sha256:[a-f0-9]{64}$")
        self.assertTrue(data["tools"]["python"]["path"])
        for name in ("clang", "wasm-ld", "node"):
            self.assertEqual(data["tools"][name], {"path": None, "version": None})
        backends = data["backends"]
        self.assertEqual(backends["interpreter"], {"tools": ["python"], "run_tools": []})
        self.assertIn("clang", backends["native"]["tools"])
        self.assertIn("wasm-ld", backends["wasm"]["tools"])
        self.assertEqual(backends["direct-wasm"], {"tools": ["python"], "run_tools": ["node"]})

    def test_malformed_manifest_has_no_partial_report(self):
        self.config.write_text("[build\n")
        result = self.cli("--json", status=1)
        self.assertEqual(result.stdout, "")
        self.assertIn("E414", result.stderr)
        self.assertIn("crank.toml", result.stderr)

    def test_collection_inspection_is_independent_of_previous_commands(self):
        from unittest.mock import patch
        from crank_lang.frontend import modules

        with patch.dict(modules._cli_collections, clear=True):
            modules.set_cli_collections([f"library={self.root}"])
            self.assertNotIn("library", modules.named_collections(self.entry, flags=[]))
            inspected = modules.named_collections(self.entry, flags=[f"library={self.src}"])
            self.assertEqual(inspected["library"], self.src)
            self.assertEqual(modules.named_collections(self.entry)["library"], self.root)
