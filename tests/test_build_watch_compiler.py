"""Native watch reacts to the selected Clang without rereading the executable."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from crank_lang.backends.c.native_build import host_target
from crank_lang.tooling.build_watch import Rounds


class CompilerWatchTests(unittest.TestCase):
    def setUp(self):
        held = tempfile.TemporaryDirectory()
        self.addCleanup(held.cleanup)
        self.root = Path(held.name).resolve()
        earlier, later = self.root / "early", self.root / "late"
        earlier.mkdir()
        later.mkdir()
        name = "clang.exe" if os.name == "nt" else "clang"
        self.first, self.second = earlier / name, later / name
        search = mock.patch.dict(os.environ, PATH=os.pathsep.join(map(str, (earlier, later))))
        search.start()
        self.addCleanup(search.stop)

    def put(self, path, text):
        path.write_text(text)
        path.chmod(0o755)

    def test_driver_precedence_replacement_and_removal_without_reading_tool_bytes(self):
        self.put(self.second, "old")
        watch = Rounds(None, None)
        with mock.patch("builtins.open", side_effect=AssertionError("watch read the compiler")):
            with watch.files: pass
            self.assertFalse(watch.files.changed(read=True))
            self.put(self.first, "new")
            self.assertEqual(set(map(Path, watch.files.changed())), {self.first})
            with watch.files: pass
            before = self.first.stat()
            temp = self.root / "next"
            self.put(temp, "two")
            os.utime(temp, ns=(before.st_atime_ns, before.st_mtime_ns))
            temp.replace(self.first)
            self.assertEqual(set(map(Path, watch.changed_during_round())), {self.first})
            with watch.files: pass
            self.first.unlink()
            self.assertEqual(set(map(Path, watch.changed_during_round())), {self.second})

    @unittest.skipIf(os.name == "nt", "requires file symlinks and hard links")
    def test_driver_symlink_can_change_destination_without_changing_the_stamp(self):
        target = self.root / "version"
        self.put(target, "one")
        alias = self.root / "alias"
        os.link(target, alias)
        self.first.symlink_to(target)
        watch = Rounds(None, None)
        with watch.files: pass
        self.first.unlink()
        self.first.symlink_to(alias)
        self.assertEqual(set(watch.changed_during_round()), {str(self.first)})

    def test_a_missing_compiler_retries_and_repair_needs_no_source_edit(self):
        self.put(self.second, "one")
        out = self.root / "out"
        out.mkdir()
        program = host_target().program_name
        installed, attempts, answers = out / program, [], []

        def build(watch):
            if not self.second.exists():
                attempts.append("missing")
                return 1, "", "missing compiler"
            value = self.second.read_text()
            attempts.append(value)
            staged = self.root / program
            staged.write_text(value)
            if value == "two": self.second.unlink()
            try: watch.install([staged], out)
            except ValueError as error: return 1, "", str(error)
            return 0, "", ""

        def publish(number, changed, watched, status, output, errors):
            answers.append((status, installed.read_text(), errors))

        def no_wait(_):
            if not steps: self.fail("watch missed a compiler change")
            steps.pop()

        steps = list(range(40))
        watch = Rounds(build, publish, sleep=no_wait, incremental=True)
        watch.round(1, set())
        self.put(self.second, "two")
        watch.round(2, watch.wait())
        self.put(self.second, "three")
        watch.round(3, watch.wait())
        self.assertEqual(attempts, ["one", "two", "missing", "three"])
        self.assertEqual(answers, [(0, "one", ""), (1, "one", "missing compiler"), (0, "three", "")])
