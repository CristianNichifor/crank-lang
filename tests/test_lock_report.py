"""Read-only, machine-readable project inventory checks."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.frontend import lockfile

ROOT = Path(__file__).resolve().parents[1]


class LockReportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="lock report ")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.app, self.lib = self.base / "app", self.base / "library"
        self.app.mkdir()
        self.lib.mkdir()
        self.config = self.app / "crank.toml"
        self.config.write_text('[collections]\nrates = "../library"\n')
        self.source = self.lib / "shipping.crk"
        self.source.write_bytes((ROOT / "applications/package_client/rates/shipping.crk").read_bytes())
        self.lock = self.app / "crank.lock"

    def pin(self):
        self.assertEqual(lockfile.lock_command(self.app, out=lambda _: None), 0)

    def report(self, status, flags=None):
        expected = self.lock.read_bytes() if self.lock.exists() else None
        lines = []
        code = lockfile.lock_command(self.app, check=True, as_json=True, out=lines.append, flags=flags)
        self.assertEqual(code, {"current": 0, "missing": 1, "stale": 1, "error": 2}[status])
        self.assertEqual(self.lock.read_bytes() if self.lock.exists() else None, expected)
        line, = lines
        data = json.loads(line)
        self.assertEqual((data["schema"], data["schema_version"]), ("crank.lock.check", 1))
        self.assertEqual(data["status"], status)
        self.assertEqual(data["ok"], code == 0)
        self.assertEqual(data["lock"], str(self.lock))
        if status != "error":
            self.assertEqual(data["pending_caches"], [])
        return data

    def test_missing_current_and_layout(self):
        self.assertIn("run crank lock", self.report("missing")["diagnostics"][0])
        self.pin()
        data = self.report("current")
        self.assertEqual((data["changes"], data["diagnostics"]), ([], []))
        self.lock.write_bytes(self.lock.read_bytes() + b"\n")
        change, = self.report("stale")["changes"]
        self.assertEqual(change["kind"], "layout")

    def test_inventory_changes_keep_both_values_and_human_order(self):
        (self.lib / "gone.crk").touch()
        self.pin()
        compiler = lockfile.compiler_identity().encode()
        self.lock.write_bytes(self.lock.read_bytes().replace(compiler, b"old compiler"))
        (self.lib / "gone.crk").unlink()
        (self.lib / "new.crk").touch()
        old = lockfile.bytes_digest(self.source.read_bytes())
        self.source.write_bytes(self.source.read_bytes() + b"\n")
        changes = self.report("stale")["changes"]
        self.assertEqual([c["kind"] for c in changes], ["compiler", "tree", "source", "source", "source"])
        self.assertEqual(changes[0]["locked"], "old compiler")
        self.assertEqual([c["path"] for c in changes[2:]], ["gone.crk", "new.crk", "shipping.crk"])
        self.assertIsNone(changes[2]["current"])
        self.assertIsNone(changes[3]["locked"])
        self.assertEqual(changes[4]["root"], "rates")
        self.assertEqual(changes[4]["locked"], old)
        self.assertEqual(changes[4]["current"], lockfile.bytes_digest(self.source.read_bytes()))
        lines = []
        self.assertEqual(lockfile.lock_command(self.app, check=True, out=lines.append), 1)
        self.assertEqual(lines[:-1], [c["message"] for c in changes])

    def test_collection_overrides_are_scoped_to_the_request(self):
        self.pin()
        other = self.base / "second"
        other.mkdir()
        (other / self.source.name).write_bytes(self.source.read_bytes())
        change, = self.report("stale", [f"rates={other}"])["changes"]
        self.assertEqual((change["kind"], change["locked"], change["current"]),
                         ("root_path", "../library", "../second"))
        self.report("current")
        self.config.write_text('[collections]\nsecond = "../second"\n')
        self.assertEqual([c["kind"] for c in self.report("stale")["changes"]], ["root_removed", "root_added"])

    def test_c_input_change_retains_review_notes(self):
        self.pin()
        manifest = "c-inputs.toml"
        (self.lib / manifest).write_bytes((ROOT / "libraries/sqlite" / manifest).read_bytes())
        data = self.report("stale")
        tree, change = data["changes"]
        self.assertEqual((tree["kind"], change["kind"], change["path"]), ("tree", "c_input", manifest))
        self.assertIn("sqlite3", data["diagnostics"][0])
        self.assertIn("allow-c", data["diagnostics"][1])

    def test_missing_cache_reports_the_locked_version_or_commit_offline(self):
        rev = "a" * 40
        for kind, origin, option in (
                ("registry", "registry+1.2.3#MIT", "--version 1.2.3"),
                ("git", f"git+local#{rev}", f"--rev {rev}"),
                ("git", f"git+https://example.invalid/rates#{rev}", f"--rev {rev}")):
            with self.subTest(origin=origin):
                cache = self.app / f".crank-{kind}" / "rates"
                self.config.write_text(f'[collections]\nrates = ".crank-{kind}/rates"\n')
                self.lock.write_text(lockfile.lock_text(self.app, {"rates": cache}, {"rates": origin},
                                                       staged={"rates": self.lib}))
                data = self.report("error")
                self.assertIn("root is not a directory", data["diagnostics"][0])
                self.assertIn("crank add rates", data["diagnostics"][1])
                self.assertIn(option, data["diagnostics"][1])
                self.assertNotIn("example.invalid", data["diagnostics"][1])
                self.assertEqual(data["pending_caches"], [
                    dict(name="rates", kind=kind, revision=rev if kind == "git" else "1.2.3")])
                lines = []
                self.assertEqual(lockfile.lock_command(self.app, check=True, out=lines.append), 2)
                self.assertEqual(lines, data["diagnostics"])
                self.assertFalse(cache.parent.exists())
                self.assertEqual(len(self.report("error", [f"rates={self.base / 'missing'}"])["diagnostics"]), 1)

    def test_check_lists_all_missing_pins_before_the_first_restore(self):
        rev = "b" * 40
        manifest = '[collections]\ntaxes = ".crank-git/taxes"\nrates = ".crank-registry/rates"\n'
        self.config.write_text(manifest)
        roots = {"taxes": self.app / ".crank-git/taxes", "rates": self.app / ".crank-registry/rates"}
        origins = {"taxes": f"git+local#{rev}", "rates": "registry+1.2.3#MIT"}
        self.lock.write_text(lockfile.lock_text(self.app, roots, origins, staged=dict.fromkeys(roots, self.lib)))
        report = self.report("error")
        self.assertEqual(report["pending_caches"], [
            dict(name="rates", kind="registry", revision="1.2.3"),
            dict(name="taxes", kind="git", revision=rev),
        ])
        messages = report["diagnostics"]
        self.assertIn("rates root is not a directory", messages[0])
        self.assertEqual(messages[1:], [
            "Restore the pinned cache with crank add rates --registry DIRECTORY --version 1.2.3",
            f"Restore the pinned cache with crank add taxes --git REPOSITORY --rev {rev}",
        ])
        lines = []
        self.assertEqual(lockfile.lock_command(self.app, check=True, out=lines.append), 2)
        self.assertEqual(lines, messages)
        original = self.lock.read_bytes()
        lines.clear()
        self.assertEqual(lockfile.lock_command(self.app, out=lines.append), 2)
        self.assertEqual(lines, messages[:1])
        self.assertEqual(self.lock.read_bytes(), original)
        self.assertFalse(any(root.parent.exists() for root in roots.values()))

        # A local override needs no restore. A missing local dependency blocks every restore.
        override = self.report("error", [f"rates={self.lib}"])
        self.assertEqual(override["diagnostics"][1:], messages[2:])
        self.assertEqual(override["pending_caches"], report["pending_caches"][1:])
        self.config.write_text(manifest + 'units = "../missing"\n')
        blocked = self.report("error")
        message, = blocked["diagnostics"]
        self.assertIn("units root is not a directory", message)
        self.assertEqual(blocked["pending_caches"], [])

    def test_missing_cache_needs_a_replayable_origin_and_complete_tree_for_advice(self):
        rev = "a" * 40
        cache = self.app / ".crank-git/rates"
        self.config.write_text('[collections]\nrates = ".crank-git/rates"\n')
        text = lockfile.lock_text(self.app, {"rates": cache}, {"rates": f"git+local#{rev}"},
                                  staged={"rates": self.lib})
        for candidate in (text.replace("git+local", "git+https://example.invalid"),
                          text.replace("git+local", "git+https://example.invalid/bad path"),
                          "".join(line for line in text.splitlines(True) if not line.startswith("tree ="))):
            with self.subTest(candidate=candidate):
                self.lock.write_text(candidate)
                message, = self.report("error")["diagnostics"]
                self.assertIn("rates root is not a directory", message)

    def test_missing_local_root_never_suggests_a_cache_restore(self):
        self.pin()
        self.lib.rename(self.base / "moved")
        message, = self.report("error")["diagnostics"]
        self.assertIn("root is not a directory", message)

    def test_bad_lock_manifest_and_flags(self):
        self.lock.write_bytes(b"lock = 0\n")
        self.assertIn("format", self.report("error")["diagnostics"][0])
        self.config.write_text('[package]\nname = 1\n')
        self.assertIn("E800", self.report("error")["diagnostics"][0])
        self.assertIn("--collection", self.report("error", ["no-directory"])["diagnostics"][0])

    def test_cli_json_alone_does_not_create_a_lock(self):
        result = subprocess.run([sys.executable, ROOT / "crank", "lock", "--json"],
                                cwd=self.app, text=True, capture_output=True, timeout=30)
        self.assertEqual((result.returncode, result.stderr), (2, ""))
        self.assertIn("requires --check", json.loads(result.stdout)["diagnostics"][0])
        self.assertFalse(self.lock.exists())
