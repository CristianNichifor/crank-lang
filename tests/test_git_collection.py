"""Git dependencies read committed blobs and rebuild without a remote."""
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

CRANK = Path(__file__).resolve().parents[1] / "crank"


@unittest.skipUnless(shutil.which("git"), "requires Git")
class GitCollectionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.app, self.repo = root / "app", root / "source repo"
        self.app.mkdir()
        self.repo.mkdir()
        self.config = self.app / "crank.toml"
        self.config.write_text('[package]\nname = "demo"\n')
        self.lock = self.app / "crank.lock"
        (self.app / "main.crk").write_text('import "math:numbers"\nfn main() -> i32 { return numbers.seven() }\n')
        self.source = self.repo / "numbers.crk"
        self.cached = self.app / ".crank-git/math/numbers.crk"
        self.git("init", "--template=")
        self.git("config", "core.autocrlf", "false")
        self.rev = self.commit("pub fn seven() -> i32 { return 7 }\n")

    def git(self, *args):
        return subprocess.check_output(["git", "-c", "user.name=Tests", "-c", "user.email=test@example.invalid",
                                        "-c", "commit.gpgsign=false", *args], cwd=self.repo, text=True,
                                       stderr=subprocess.PIPE).strip()

    def commit(self, source):
        self.source.write_bytes(source.encode())
        self.git("add", "numbers.crk")
        self.git("commit", "-m", "numbers")
        return self.git("rev-parse", "HEAD")

    def cli(self, *args, fail=False):
        result = subprocess.run([sys.executable, CRANK, *args], cwd=self.app, text=True, capture_output=True)
        output = result.stdout + result.stderr
        self.assertNotIn("Traceback", output)
        self.assertEqual(result.returncode == 0, not fail, output)
        return output

    def add(self, *flags, fail=False):
        return self.cli("add", "math", "--git", self.repo, "--rev", self.rev, *flags, fail=fail)

    def test_local_dry_run_reads_the_commit_and_preserves_a_dirty_worktree(self):
        committed = self.source.read_bytes()
        self.source.write_bytes(b"dirty")
        before = self.config.read_bytes()
        preview = json.loads(self.add("--dry-run", "--json", "--diff"))
        self.assertIn(f'+origin = "git+local#{self.rev}"', preview["diff"])
        self.assertIn('+path = ".crank-git/math"', preview["diff"])
        self.assertEqual(preview["cache"], "install")
        self.assertEqual(preview["changes"][0]["after"], "sha256:" + sha256(committed).hexdigest())
        self.assertFalse(self.lock.exists())
        self.assertFalse((self.app / ".crank-git").exists())
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual(self.source.read_bytes(), b"dirty")
        self.add()
        self.assertEqual(preview["lock"]["after"], "sha256:" + sha256(self.lock.read_bytes()).hexdigest())
        self.repo.rename(self.repo.with_name("gone"))
        self.assertIn(f"reuse git+local#{self.rev}", self.add("--dry-run"))

    def test_committed_bytes_offline_and_restore(self):
        self.source.write_bytes(b"dirty")
        self.add()
        original = self.lock.read_bytes()
        self.assertIn(f"git+local#{self.rev}", original.decode())
        self.assertNotIn(str(self.repo), original.decode())
        self.assertEqual(self.cached.read_bytes(), b"pub fn seven() -> i32 { return 7 }\n")
        shutil.rmtree(self.cached.parent)
        self.add()
        self.repo.rename(self.repo.with_name("gone"))
        self.add()
        self.cli("check", "main.crk")
        self.cli("lock", "--check")
        self.assertEqual(self.lock.read_bytes(), original)

    def test_update_rolls_back_on_invalid_sources(self):
        self.add()
        original = self.lock.read_bytes(), self.cached.read_bytes()
        self.rev = self.commit("fn f() { unsafe {} }\n")
        self.add("--update", fail=True)
        self.assertEqual((self.lock.read_bytes(), self.cached.read_bytes()), original)
        self.cli("lock", "--check")

    def test_update_and_drift(self):
        self.add()
        self.rev = self.commit("pub fn seven() -> i32 { return 8 }\n")
        self.assertIn("--update", self.add(fail=True))
        self.add("--update")
        original = self.lock.read_bytes()
        self.assertEqual(self.cached.read_bytes(), self.source.read_bytes())
        self.cached.write_text("changed")
        self.add("--update", fail=True)
        self.cli("lock", fail=True)
        self.cli("add", "math", "--path", self.cached.parent, "--update", fail=True)
        self.assertEqual(self.lock.read_bytes(), original)

    def test_refuse_unpinned_protocol_and_unsafe(self):
        before = self.config.read_bytes()
        self.cli("add", "math", "--git", self.repo, "--rev", "HEAD", fail=True)
        for url in ("ext::helper", "file:///tmp", "https://user@host/repo", "ssh://example/repo"):
            self.cli("add", "math", "--git", url, "--rev", self.rev, fail=True)
        self.rev = self.commit("fn f() { unsafe {} }\n")
        self.assertIn("allow-unsafe", self.add(fail=True))
        self.assertFalse(self.lock.exists())
        self.assertFalse(self.cached.exists())
        self.assertEqual(self.config.read_bytes(), before)

    def test_reject_symlink_tree_without_checkout(self):
        oid = self.git("rev-parse", "HEAD:numbers.crk")
        self.git("update-index", "--add", "--cacheinfo", f"120000,{oid},link")
        self.git("commit", "-m", "symlink")
        self.rev = self.git("rev-parse", "HEAD")
        self.assertIn("symlinks", self.add(fail=True))
        self.assertFalse(self.lock.exists())
