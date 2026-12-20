"""Checked Direct Wasm release reuse through the normal build command."""
from argparse import Namespace
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm import artifact_reuse
from crank_lang.frontend.modules import compile_path

ROOT = Path(__file__).resolve().parents[1]


class DirectReuseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.entry = self.root / "main.crk"
        self.part = self.root / "part.crk"
        self.entry.write_text("import part.{answer}\nfn main() { print(answer()) }\n")
        self.part.write_text("pub fn answer() -> i32 { return 7 }\n")
        self.out = self.root / "out"

    def build(self, *options, hit=False, error=None, fresh=False):
        profile = self.root / "compiler.json"
        profile.unlink(missing_ok=True)
        out = self.root / "fresh" if fresh else self.out
        cmd = [sys.executable, ROOT / "crank", "build", self.entry, "--target", "wasm",
               "--wasm-backend", "direct", "--release", "-o", out, *options]
        if not fresh: cmd.append("--reuse-direct")
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60,
                                env=dict(os.environ, UNI_COMPILER_PROFILE=str(profile)))
        if error:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(error, result.stderr)
            return
        self.assertEqual(result.returncode, 0, result.stderr)
        record = json.loads(profile.read_text())
        self.assertEqual(record["counters"].get("direct_artifacts_reused", 0), int(hit))
        emissions = sum(row["phase"] == "Direct Wasm emission" for row in record["events"])
        self.assertEqual(emissions, int(not hit) + int("--reproduce-check" in options))
        self.assertEqual(result.stdout.splitlines(), [str(out / name) for name in artifact_reuse.FILES])
        return [(out / name).read_bytes() for name in artifact_reuse.FILES]

    def test_dependency_changes_and_clean_build_equivalence(self):
        initial = self.build()
        self.assertEqual(initial, self.build(hit=True))
        self.part.write_text("pub fn answer() -> i32 { return 11 }\n")
        changed = self.build()
        self.assertNotEqual(changed[0], initial[0])
        self.assertEqual(changed, self.build(fresh=True))
        self.assertEqual(changed, self.build(hit=True))
        if shutil.which("node"):
            result = subprocess.run(["node", ROOT / "runtime/js/wasm-call.mjs", self.out, "__run"],
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "11")
        self.part.write_text("pub fn wrong() {}\n")
        self.build(error="answer")

    def test_changed_permissions_options_and_evidence(self):
        expected = self.build()
        self.build("--no-wasm-fuse-try-push")
        config = self.root / "crank.toml"
        config.write_text('[permissions]\nproject = ["output"]\n')
        self.build("--no-wasm-fuse-try-push")
        self.build("--no-wasm-fuse-try-push", hit=True)
        config.write_text("[permissions]\nproject = []\n")
        self.build("--no-wasm-fuse-try-push", error="E410")
        config.unlink()
        self.build()
        for name in (*artifact_reuse.FILES, artifact_reuse.RECEIPT, "module.features.json"):
            with self.subTest(name=name):
                (self.out / name).write_bytes(b"edited")
                self.assertEqual(expected, self.build())
        self.assertFalse((self.out / "module.features.json").exists())
        self.build("--wasi", error="--reuse-direct requires")

    def test_repair_separates_hard_linked_outputs_before_recording_digests(self):
        expected = self.build()
        wasm = self.out / "module.wasm"
        manifest = self.out / "module.json"
        wasm.unlink()
        try:
            wasm.hardlink_to(manifest)
        except OSError as error:
            self.skipTest(f"hard links unavailable: {error}")
        self.assertEqual(expected, self.build())
        self.assertFalse(wasm.samefile(manifest))
        self.assertEqual(expected, self.build(hit=True))

    def test_repair_replaces_symlink_without_modifying_its_target(self):
        expected = self.build()
        outside = self.root / "other.wasm"
        wasm = self.out / "module.wasm"
        wasm.replace(outside)
        try:
            wasm.symlink_to(outside)
        except OSError as error:
            self.skipTest(f"symlinks unavailable: {error}")
        # A link with the expected digest still requires fresh publication.
        self.assertEqual(expected, self.build())
        self.assertFalse(wasm.is_symlink())
        self.assertEqual(expected, self.build(hit=True))
        self.assertEqual(outside.read_bytes(), expected[0])

    def test_reproduction_always_emits_the_reference(self):
        expected = self.build("--reproduce-check")
        self.assertEqual(expected, self.build("--reproduce-check", hit=True))

    def test_identity_checks_compiler_and_lock(self):
        _, checker, diagnostics, _ = compile_path(self.entry, target="wasm")
        self.assertFalse(diagnostics)
        args = Namespace(target="wasm")
        original = artifact_reuse.identity(args, checker)
        with patch.object(artifact_reuse.build_facts, "compiler_sha256", return_value="changed"):
            self.assertNotEqual(original, artifact_reuse.identity(args, checker))
        checker.lock_sha256 = "modified"
        self.assertNotEqual(original, artifact_reuse.identity(args, checker))
