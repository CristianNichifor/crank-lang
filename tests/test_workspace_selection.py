"""Workspace actions select declared paths before opening projects or starting children."""
from contextlib import chdir, redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import crank


class WorkspaceSelectionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.config = self.root / "crank.toml"
        self.config.write_text('[workspace]\nmembers = ["z/app", "other", "a/app"]\n')
        self.nested = self.root / "invocation"
        self.nested.mkdir()
        for name in ("z/app", "a/app"):
            project = self.root / name
            project.mkdir(parents=True)
            (project / "crank.toml").write_text('[package]\nname = "app"\n')
            (project / "main.crk").write_text("fn main() {}\n")

    def cli(self, *args, status=0):
        with chdir(self.nested), redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            code = crank.main(["workspace", *args])
        self.assertEqual(code, status, out.getvalue() + err.getvalue())
        return out.getvalue(), err.getvalue()

    def test_action_options_and_output_paths(self):
        for action, options, expected in (
            ("check", [], []),
            ("run", [], ["--backend", "interpreter"]),
            ("test", ["--backend", "all"], ["--backend", "all"]),
            ("doc", ["--target", "wasm"], ["--target", "wasm"]),
            ("bench", ["--repeat", "3"], ["--repeat", "3"]),
            ("build", [], ["--target", "both", "-o", self.root / "outputs/workspace/a/app"]),
            ("build", ["-o", "out"], ["--target", "both", "-o", self.nested / "out/a/app"]),
            ("lock", ["--check"], ["--check"]),
        ):
            with self.subTest(action=action, options=options), patch("subprocess.run") as run:
                run.return_value.returncode = 0
                self.cli(action, "--member", "a/app", *options)
                run.assert_called_once()
                project = self.root / "a/app"
                self.assertEqual(run.call_args.kwargs["cwd"], project)
                self.assertEqual(run.call_args.args[0][2:], [action, project / "main.crk", *expected])

    def test_lock_checks_all_selected_in_manifest_order_without_writing(self):
        out, err = self.cli("lock", "--check", "--json", "--member=a/app", "--member", "z/app", status=1)
        report = json.loads(out)
        self.assertFalse(report["ok"])
        self.assertEqual([m["member"] for m in report["members"]], ["z/app", "a/app"])
        self.assertEqual([m["result"]["status"] for m in report["members"]], ["missing", "missing"])
        self.assertEqual(err.splitlines(), ["lock z/app", "lock a/app"])
        self.assertEqual(list(self.root.rglob("crank.lock")), [])

    @patch("subprocess.run")
    def test_run_stops_at_first_selected_failure(self, run):
        run.return_value.returncode = 7
        _, err = self.cli("run", "--member", "a/app", "--member", "z/app", status=7)
        self.assertEqual(err.splitlines(), ["run z/app"])
        run.assert_called_once()

    @patch("subprocess.run")
    def test_member_requires_path_and_lock_requires_check(self, run):
        for args in (("check", "--member"), ("lock", "--member", "z/app")):
            with self.subTest(args=args), self.assertRaises(SystemExit) as error:
                self.cli(*args)
            self.assertEqual(error.exception.code, 2)
        run.assert_not_called()

    def test_bad_selection_prevents_all_work(self):
        for name in ("", "app", "A/app", "../a/app", "./a/app", "a//app", "a/app/", "z/app"):
            with self.subTest(name=name), patch("subprocess.run") as run:
                out, err = self.cli("doc", "--json", "--member", "z/app", "--member", name, status=1)
                run.assert_not_called()
                self.assertEqual(err, "")
                report = json.loads(out)
                self.assertFalse(report["ok"])
                self.assertEqual(report["members"], [])
                reason = "duplicate" if name == "z/app" else "unknown"
                self.assertIn(f"{reason} workspace member {name!r}", report["diagnostics"][0])

    @patch("subprocess.run")
    def test_preflight_validates_all_selected_entries_and_root_manifest(self, run):
        (self.root / "a/app/main.crk").unlink()
        _, err = self.cli("check", "--member", "z/app", "--member", "a/app", status=1)
        self.assertIn("main.crk", err)
        self.config.write_text('[workspace]\nmembers = ["z/app", "../other"]\n')
        _, err = self.cli("check", "--member", "z/app", status=1)
        self.assertIn("E414", err)
        run.assert_not_called()

    @patch("subprocess.run")
    def test_no_selection_requires_every_project(self, run):
        _, err = self.cli("check", status=1)
        self.assertIn("other", err)
        run.assert_not_called()
