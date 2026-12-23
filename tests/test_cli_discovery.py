"""Grouped help, the commands printed after project creation and the offline version report."""
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

from crank_lang.frontend.lockfile import compiler_identity
from crank_lang.tooling import cli_help, version_info
from scripts import install

ROOT = Path(__file__).resolve().parents[1]
COMMIT = "0123456789abcdef0123456789abcdef01234567"
OTHER = "fedcba9876543210fedcba9876543210fedcba98"


class Cli(unittest.TestCase):
    launcher = ROOT / "crank"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def cli(self, *args, cwd=None, code=0, launcher=None, **variables):
        env = {**os.environ, **variables}
        env.pop("PYTHONPATH", None)
        result = subprocess.run([sys.executable, str(launcher or self.launcher), *args], cwd=cwd or self.root,
                                env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, code, (args, result.stdout, result.stderr))
        self.assertNotIn("Traceback", result.stderr)
        return result

    def toolchain(self, name="toolchain"):
        """The installed layout from the working tree, so it holds the code under test."""
        target = self.root / name
        target.mkdir()
        skip = shutil.ignore_patterns("__pycache__")
        for entry in install.INPUTS:
            source = ROOT / entry
            if source.is_dir():
                shutil.copytree(source, target / entry, ignore=skip)
            else:
                shutil.copy2(source, target / entry)
        return target


class GroupedHelpTests(Cli):
    def registered(self):
        refused = self.cli("no-such-command", code=2).stderr
        return [name.strip(" '") for name in re.search(r"\(choose from (.*)\)", refused).group(1).split(",")]

    def test_every_command_is_listed_once_under_a_task(self):
        text = self.cli("--help").stdout
        listed = re.findall(r"^  ([a-z][a-z-]*)(?:  |$)", text, re.M)
        self.assertEqual(sorted(listed), sorted(self.registered()))
        self.assertNotIn("Other commands", text)
        for title, names in cli_help.GROUPS:
            self.assertIn(f"\n{title}:\n", text)
            for name in names:
                self.assertRegex(text, rf"(?m)^  {re.escape(name)}(  +\S|\n {{22}}\S)", name)
        daily = text.index("Daily workflow:")
        self.assertLess(text.index("Start a project:"), daily)
        self.assertLess(daily, text.index("Compiler inspection:"))
        for alias in ("--version", "--explain CODE", "--explain-checks FILE"):
            self.assertIn(f"\n  {alias}", text)

    def test_help_bytes_do_not_depend_on_the_terminal(self):
        plain = self.cli("--help", cwd=ROOT).stdout
        self.assertEqual(self.cli("-h", COLUMNS="200", FORCE_COLOR="1", TERM="xterm-256color").stdout, plain)
        self.assertEqual(self.cli("--help", COLUMNS="20", NO_COLOR="1", TERM="dumb").stdout, plain)
        self.assertNotIn("\x1b", plain)
        self.assertTrue(plain.isascii())
        self.assertLessEqual(max(map(len, plain.splitlines())), cli_help.WIDTH)

    def test_unknown_command_is_never_hidden(self):
        self.assertEqual(cli_help.grouped(["later", "run", "new"]),
                         [("Start a project", ["new"]), ("Daily workflow", ["run"]), ("Other commands", ["later"])])
        text = cli_help.render({"later": "Summary of a later command", "undescribed": None}, "About")
        self.assertIn("Other commands:\n  later               Summary of a later command\n  undescribed\n", text)
        names = [name for _, group in cli_help.GROUPS for name in group]
        self.assertEqual(len(names), len(set(names)))

    def test_missing_command_points_to_the_list(self):
        refused = self.cli(code=2)
        self.assertEqual(refused.stdout, "")
        self.assertIn("crank --help lists the commands", refused.stderr)
        self.assertIn("--name", self.cli("new", "--help").stdout)
        self.assertIn("--json", self.cli("version", "--help").stdout)


class NextCommandTests(Cli):
    def follow(self, stdout, cwd, launcher=None):
        """Run the printed commands in order, as a user who pastes them would."""
        outputs = {}
        for line in stdout.split("Next commands:\n", 1)[1].splitlines():
            words = shlex.split(line)
            if words[0] == "cd":
                cwd = cwd / words[1]
                continue
            self.assertEqual(words[0], "crank", line)
            outputs[line.strip()] = self.cli(*words[1:], cwd=cwd, launcher=launcher).stdout
        return outputs

    def test_new_prints_commands_that_run_from_an_empty_directory(self):
        created = self.cli("new", "hello")
        self.assertEqual(created.stdout, "Created crank.toml and main.crk in hello\n\nNext commands:\n"
                                         "  cd hello\n  crank check\n  crank run\n  crank test\n")
        self.assertEqual(created.stderr, "")
        outputs = self.follow(created.stdout, self.root)
        self.assertEqual(list(outputs), ["crank check", "crank run", "crank test"])
        self.assertEqual(outputs["crank run"], "42\n")

    def test_init_in_place_needs_no_directory_change(self):
        created = self.cli("init", "--name", "demo")
        self.assertEqual(created.stdout, "Created crank.toml and main.crk in .\n\nNext commands:\n"
                                         "  crank check\n  crank run\n  crank test\n")
        self.assertEqual(self.follow(created.stdout, self.root)["crank run"], "42\n")
        self.assertEqual(self.cli("init", code=1).stdout, "")

    @unittest.skipUnless(os.name == "posix", "POSIX shell quoting")
    def test_directory_is_one_shell_word(self):
        for name in ("my folder", "-dash", "it's $HOME"):
            with self.subTest(name=name):
                (self.root / name).mkdir()
                created = self.cli("init", "--name", "demo", "--", name)
                line = created.stdout.splitlines()[3]
                self.assertEqual((self.root / shlex.split(line)[1]).resolve(), self.root / name)
                shell = subprocess.run(["sh", "-c", line.strip() + " && pwd -P"], cwd=self.root,
                                       capture_output=True, text=True, timeout=30)
                self.assertEqual(shell.stdout.strip(), str(self.root / name), shell.stderr)
                self.assertEqual(self.follow(created.stdout, self.root)["crank run"], "42\n")


class RevisionTests(Cli):
    def git(self, folder, head, **files):
        folder.mkdir(parents=True)
        (folder / "HEAD").write_text(head + "\n")
        for name, text in files.items():
            path = folder / name.replace("__", "/")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def test_checkout_head_forms(self):
        cases = {
            "detached": dict(head=COMMIT),
            "sha256": dict(head=COMMIT + "0" * 24),
            "branch": dict(head="ref: refs/heads/dev", refs__heads__dev=COMMIT + "\n"),
            "packed": dict(head="ref: refs/heads/dev", **{
                "packed-refs": f"# pack-refs with: peeled fully-peeled sorted\n{OTHER} refs/heads/de\n"
                               f"{COMMIT} refs/heads/dev\n^{OTHER}\n"}),
            "loose wins": dict(head="ref: refs/heads/dev", refs__heads__dev=COMMIT + "\n",
                               **{"packed-refs": f"{OTHER} refs/heads/dev\n"}),
        }
        for name, case in cases.items():
            with self.subTest(name=name):
                root = self.root / name
                self.git(root / ".git", case.pop("head"), **case)
                expected = COMMIT + "0" * 24 if name == "sha256" else COMMIT
                self.assertEqual(version_info.revision(root), (expected, "checkout"))

    def test_linked_worktree_reads_the_common_directory(self):
        main, tree = self.root / "main", self.root / "tree"
        self.git(main / ".git", "ref: refs/heads/dev", refs__heads__dev=OTHER + "\n",
                 refs__heads__topic=COMMIT + "\n")
        self.git(main / ".git/worktrees/tree", "ref: refs/heads/topic", commondir="../..\n")
        tree.mkdir()
        (tree / ".git").write_text(f"gitdir: {main / '.git/worktrees/tree'}\n")
        self.assertEqual(version_info.revision(tree), (COMMIT, "checkout"))

    def test_unreadable_checkout_is_unknown_and_ignores_stale_file(self):
        heads = ["", "ref: refs/heads/missing", "ref: ../../outside", "ref: refs/../../outside",
                 "ref: /etc/hostname", COMMIT[:39], COMMIT.upper(), "not a commit"]
        for index, head in enumerate(heads):
            with self.subTest(head=head):
                root = self.root / f"case{index}"
                self.git(root / ".git", head)
                (self.root / "outside").write_text(COMMIT + "\n")
                (root / "REVISION").write_text(OTHER + "\n")
                self.assertEqual(version_info.revision(root), (None, "checkout"))
        empty = self.root / "file"
        empty.mkdir()
        (empty / ".git").write_text("not a pointer\n")
        self.assertEqual(version_info.revision(empty), (None, "checkout"))

    def test_revision_file_must_be_a_full_commit(self):
        root = self.root / "tool"
        root.mkdir()
        self.assertEqual(version_info.revision(root), (None, None))
        for text, expected in ((COMMIT + "\n", COMMIT), (COMMIT + "\r\n", COMMIT), (COMMIT[:12] + "\n", None),
                               ("v1.0\n", None), ("", None), (f"\x1b[31m{COMMIT}\n", None)):
            with self.subTest(text=text):
                (root / "REVISION").write_bytes(text.encode())
                self.assertEqual(version_info.revision(root), (expected, "install"))
        (root / "REVISION").write_bytes(b"\xff\xfe" + COMMIT.encode())
        self.assertEqual(version_info.revision(root), (None, "install"))

    @unittest.skipUnless((ROOT / ".git").exists() and shutil.which("git"), "requires a Git checkout")
    def test_this_checkout_matches_git(self):
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
        self.assertEqual(version_info.revision(ROOT), (head, "checkout"))


class VersionCommandTests(Cli):
    def test_json_and_text_agree_and_repeat(self):
        text = self.cli("--version")
        data = json.loads(self.cli("version", "--json").stdout)
        self.assertEqual(sorted(data), ["compiler", "release", "revision", "schema", "schema_version", "source"])
        self.assertEqual((data["schema"], data["schema_version"], data["release"]), ("crank.version", 1, None))
        self.assertEqual(data["compiler"], compiler_identity())
        self.assertEqual(text.stdout, self.cli("version", cwd=ROOT, COLUMNS="20", FORCE_COLOR="1").stdout)
        self.assertEqual(self.cli("--version", "--json").stdout, json.dumps(data, sort_keys=True) + "\n")
        self.assertEqual(text.stdout.splitlines()[1], f'compiler = "{data["compiler"]}"')
        self.assertEqual(text.stderr, "")
        # --version is an alias only as the first word; other commands keep their own option.
        self.assertIn("--registry", self.cli("publish", "--version", "1.0.0", code=2).stderr)

    def test_relocated_install_identifies_itself_offline(self):
        parent = self.root / "outer repository"
        # A repository around the installation is not the toolchain's revision.
        (parent / ".git").mkdir(parents=True)
        (parent / ".git/HEAD").write_text(OTHER + "\n")
        staged = self.toolchain()
        (staged / "REVISION").write_text(COMMIT + "\n", encoding="ascii")
        tool = staged.rename(parent / "moved tool")
        launcher = tool / "crank"
        project = self.root / "project"
        project.mkdir()
        # No Git, no network client and no home directory: only the toolchain is read.
        offline = dict(launcher=launcher, cwd=project, PATH="", HOME=str(self.root / "no-home"),
                       GIT_DIR=str(parent / ".git"))
        text = self.cli("--version", **offline).stdout
        self.assertEqual(text, f"crank revision {COMMIT} (install)\n"
                               f'compiler = "{compiler_identity()}"\n')
        data = json.loads(self.cli("version", "--json", **offline).stdout)
        self.assertEqual((data["revision"], data["source"], data["compiler"]),
                         (COMMIT, "install", compiler_identity()))
        self.assertEqual(self.cli("--help", **offline).stdout, self.cli("--help").stdout)

        # The digest is the one this toolchain writes to a project's lock.
        created = self.cli("new", "hello", **offline).stdout
        self.assertIn("\n  cd hello\n  crank check\n", created)
        hello = project / "hello"
        self.assertEqual(self.cli("run", launcher=launcher, cwd=hello).stdout, "42\n")
        self.cli("lock", launcher=launcher, cwd=hello)
        self.assertIn(text.splitlines()[1], (hello / "crank.lock").read_text(encoding="utf-8").splitlines())

        # A change to a bundled module changes the digest but not the recorded revision.
        with (tool / "core/option.crk").open("a", encoding="utf-8") as stream:
            stream.write("\n// local edit\n")
        edited = json.loads(self.cli("version", "--json", **offline).stdout)
        self.assertEqual(edited["revision"], COMMIT)
        self.assertNotEqual(edited["compiler"], data["compiler"])
        self.cli("lock", "--check", launcher=launcher, cwd=hello, code=1)

    def test_tree_without_a_revision_reports_unknown(self):
        tool = self.toolchain("bare")
        for content, label in ((None, "crank revision unknown\n"),
                               ("\x1b]0;title\x07 rm -rf\n", "crank revision unknown (install)\n")):
            with self.subTest(content=content):
                if content is not None:
                    (tool / "REVISION").write_text(content)
                text = self.cli("--version", launcher=tool / "crank").stdout
                self.assertEqual(text, label + f'compiler = "{compiler_identity()}"\n')
                data = json.loads(self.cli("version", "--json", launcher=tool / "crank").stdout)
                self.assertIsNone(data["revision"])
                self.assertEqual(data["source"], None if content is None else "install")


if __name__ == "__main__":
    unittest.main()
