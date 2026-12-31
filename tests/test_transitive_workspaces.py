"""A workspace delegates collection discovery and pin verification to each member."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.frontend.lockfile import read_lock


CRANK = Path(__file__).resolve().parents[1] / "crank"


class TransitiveWorkspaces(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        (self.root / "crank.toml").write_text('[workspace]\nmembers = ["one", "two"]\n')
        for member, value in (("one", 1), ("two", 2)):
            app = self.root / member
            (app / "parser").mkdir(parents=True)
            (app / "tokens").mkdir()
            (app / "crank.toml").write_text('[resolution]\ntransitive = true\n[permissions]\n'
                                            '[collections]\nparser = "parser"\n')
            (app / "parser/crank.toml").write_text('[collections]\ntokens = "../tokens"\n')
            (app / "parser/parse.crk").write_text('import "tokens:item"\npub fn parse() -> i32 { return item.value() }\n')
            (app / "tokens/item.crk").write_text(f'pub fn value() -> i32 {{ return {value} }}\n')
            (app / "main.crk").write_text('import "parser:parse"\nimport "tokens:item"\n'
                                           'fn main() { assert(parse.parse() == item.value()) }\n')

    def command(self, *args, status=0):
        proc = subprocess.run([sys.executable, CRANK, *args], cwd=self.root, capture_output=True,
                              text=True, timeout=60)
        self.assertEqual(proc.returncode, status, proc.stdout + proc.stderr)
        return proc.stdout

    def snapshot(self):
        return {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

    def check_members(self, expected, *args, status=0):
        before = self.snapshot()
        report = json.loads(self.command("workspace", "lock", "--check", "--json", *args, status=status))
        self.assertEqual([(m["member"], m["result"]["status"]) for m in report["members"]], expected)
        self.assertEqual(self.snapshot(), before)

    def test_independent_roots_and_read_only_verification(self):
        self.command("lock", "one")
        self.command("lock", "two")
        one = read_lock(self.root / "one/crank.lock")
        two = read_lock(self.root / "two/crank.lock")
        self.assertEqual(set(one), {"parser", "tokens"})
        self.assertNotEqual(one["tokens"]["tree"], two["tokens"]["tree"])
        self.command("workspace", "check")
        self.check_members([("one", "current"), ("two", "current")])
        (self.root / "one/tokens/item.crk").write_text("pub fn value() -> i32 { return 3 }\n")
        self.check_members([("one", "stale"), ("two", "current")], status=1)
        (self.root / "one/parser/crank.toml").write_text('[collections]\ntokens = "../missing"\n')
        self.check_members([("one", "error"), ("two", "current")], status=2)
        self.check_members([("two", "current")], "--member", "two")
