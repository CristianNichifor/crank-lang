"""A failed checker must not hide a different project's lock status."""
from contextlib import chdir, redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import crank


def checked(status, state):
    report = dict(schema="crank.lock.check", schema_version=1, ok=status == 0,
                  status=state, lock="crank.lock", changes=[], diagnostics=[], pending_caches=[])
    return CompletedProcess([], status, json.dumps(report).encode())


class WorkspaceLockFailures(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        (self.root / "crank.toml").write_text('[workspace]\nmembers = ["a", "b", "c"]\n')
        for member in ("a", "b", "c"):
            project = self.root / member
            project.mkdir()
            (project / "crank.toml").write_text("")
            (project / "main.crk").touch()

    def check(self, middle, as_json=True):
        outcomes = [checked(1, "stale"), middle, checked(0, "current")]
        args = ["workspace", "lock", "--check"]
        if as_json: args.append("--json")
        with (chdir(self.root), patch("subprocess.run", side_effect=outcomes) as run,
              redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err):
            status = crank.main(args)
        self.assertEqual(status, 2)
        self.assertEqual([call.kwargs["cwd"].name for call in run.call_args_list], ["a", "b", "c"])
        if not as_json:
            self.assertEqual(out.getvalue(), "")
            return err.getvalue()
        report = json.loads(out.getvalue())
        self.assertFalse(report["ok"])
        self.assertEqual([m["member"] for m in report["members"]], ["a", "b", "c"])
        rows = [m["result"] for m in report["members"]]
        self.assertEqual([r["status"] for r in rows], ["stale", "error", "current"])
        self.assertEqual(rows[1]["schema"], "crank.lock.check")
        self.assertFalse(rows[1]["ok"])
        return rows[1]["diagnostics"][0]

    def test_launch_failure_keeps_previous_results_and_continues(self):
        for as_json in (True, False):
            with self.subTest(as_json=as_json):
                message = self.check(OSError("resource unavailable"), as_json)
                self.assertIn("member 'b'", message)
                self.assertIn("resource unavailable", message)

    def test_abnormal_exit_is_not_a_stale_lock(self):
        for code in (-9, 127):
            with self.subTest(code=code):
                self.assertIn(str(code), self.check(CompletedProcess([], code, b"")))

    def test_missing_or_contradictory_json_is_a_checker_error(self):
        stale = checked(1, "stale")
        for response in (CompletedProcess([], 1, b""), CompletedProcess([], 0, b"null"),
                         CompletedProcess([], 0, stale.stdout), checked(0, "missing")):
            with self.subTest(response=response):
                self.assertIn("invalid", self.check(response))
