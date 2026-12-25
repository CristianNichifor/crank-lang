"""Programs that run or build at the same time never share an output folder."""
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from http.server import HTTPServer
from pathlib import Path
from unittest.mock import patch

import crank
from crank_lang.tooling import run_folders
from crank_lang.tooling.run_folders import MARKER, build_folder, lock, run_folder

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = "program.exe" if os.name == "nt" else "program"


def program(text): return f'fn main() {{ print("{text}") }}\n\ntest "{text}" {{ print("{text}") }}\n'


def cli(*arguments):
    done = subprocess.run([sys.executable, str(ROOT / "crank"), *map(str, arguments)], capture_output=True, text=True, timeout=300)
    if done.returncode: raise AssertionError(done.stdout + done.stderr)
    return done.stdout


class FolderCase(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.parent = self.root / "outputs"

    def source(self, folder, text="one"):
        path = self.root / folder / "main.crk"
        path.parent.mkdir(exist_ok=True)
        path.write_text(program(text))
        return path


class CommandTests(FolderCase):
    def run_with(self, other, backend, source):
        """The output of crank run SOURCE when other() happens between its build and its start."""
        real, started = subprocess.run, []

        def run(command, *arguments, **options):
            if not started and (Path(command[0]).name == PROGRAM or "__run" in command):
                started.append(True)
                other()
                return real(command, *arguments, **{**options, "stdout": output})
            return real(command, *arguments, **options)

        with tempfile.TemporaryFile("w+") as output:
            with patch.object(sys, "argv", ["crank", "run", "--backend", backend, str(source)]), \
                    patch.object(subprocess, "run", run):
                self.assertEqual(crank.main(), 0)
            self.assertTrue(started)
            output.seek(0)
            return output.read()

    def test_programs_with_the_same_file_name(self):
        first, second = self.source("a", "first"), self.source("b", "second")
        for backend in ("native", "wasm", "direct-wasm"):
            with self.subTest(backend=backend):
                other = lambda: self.assertEqual(cli("run", "--backend", "native", second), "second\n") if backend == "native" \
                    else cli("run", "--backend", backend, second)
                self.assertEqual(self.run_with(other, backend, first), "first\n")

    def test_two_runs_of_one_file(self):
        source = self.source("a", "before")

        def edit_and_run():
            source.write_text(program("after"))
            self.assertEqual(cli("run", "--backend", "native", source), "after\n")
        self.assertEqual(self.run_with(edit_and_run, "native", source), "before\n")

    def test_tests_with_the_same_file_name(self):
        sources = {text: self.source(text, text) for text in ("first", "second", "third")}
        running = {text: subprocess.Popen([sys.executable, str(ROOT / "crank"), "test", "--backend", "all", str(path)],
                                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) for text, path in sources.items()}
        for text, process in running.items():
            output = process.communicate(timeout=300)[0]
            self.assertEqual(process.returncode, 0, output)
            for other in sources.keys() - {text}: self.assertNotIn(other, output)

    def test_builds_without_an_output_folder(self):
        programs = {}
        for text in ("first", "second"):
            paths = cli("build", "--target", "native", self.source(text, text)).splitlines()
            programs[text] = next(path for path in paths if Path(path).name == PROGRAM)
        for text, path in programs.items():
            self.assertEqual(subprocess.run([path], capture_output=True, text=True).stdout, text + "\n")

    def test_the_playground_starts_with_the_numeric_example(self):
        from crank_lang.tooling.playground import Handler
        cli("build", "--target", "wasm", ROOT / "examples/numeric.crk")
        cli("build", "--target", "wasm", self.source("a"))
        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}/module.json", timeout=120) as reply:
                self.assertIn("sum_to", json.load(reply))
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    def test_a_repeated_run_reuses_its_objects(self):
        source = self.source("a")
        folders = []
        real = run_folders.claim
        with patch.object(run_folders, "claim", lambda *arguments, **options: folders.append(arguments[0]) or real(*arguments, **options)):
            for _ in range(2):
                with patch.object(sys, "argv", ["crank", "run", "--backend", "native", str(source)]), \
                        redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    self.assertEqual(crank.main(), 0)
        self.assertEqual(folders[0], folders[1])
        units = json.loads((folders[0] / ".native-cache/build.json").read_text())["units"]
        self.assertTrue(units)
        self.assertTrue(all(unit["reused"] for unit in units), units)


class RunFolderTests(FolderCase):
    def names(self): return sorted(path.name for path in self.parent.iterdir())

    def test_the_folder_of_a_second_run_goes_with_it(self):
        source = self.source("a")
        with run_folder(source, parent=self.parent) as first:
            with run_folder(source, parent=self.parent) as second, run_folder(source, parent=self.parent) as third:
                self.assertEqual(len({first, second, third}), 3)
            self.assertEqual(self.names(), [first.name])
        with run_folder(source, parent=self.parent) as again: self.assertEqual(again, first)

    def test_a_killed_run_gives_its_folder_back(self):
        source = self.source("a")
        code = ("import os, sys; from pathlib import Path; from crank_lang.tooling.run_folders import run_folder\n"
                "with run_folder(sys.argv[1], parent=Path(sys.argv[2])) as one, run_folder(sys.argv[1], parent=Path(sys.argv[2])) as two:\n"
                "    os._exit(37)")
        child = subprocess.run([sys.executable, "-c", code, str(source), str(self.parent)], cwd=ROOT, timeout=60)
        self.assertEqual(child.returncode, 37)
        self.assertEqual(len(self.names()), 2)
        with run_folder(source, parent=self.parent) as folder: self.assertEqual(self.names(), [folder.name])

    def test_unused_folders_go(self):
        sources = [self.source(f"s{i}") for i in range(6)]
        with patch.object(run_folders, "KEPT_FOLDERS", 3), run_folder(sources[0], parent=self.parent) as busy:
            for i, source in enumerate(sources[1:], 1):
                with run_folder(source, parent=self.parent) as last: pass
                os.utime(last / MARKER, times=(i, i))
            os.utime(busy / MARKER, times=(0, 0))
            with run_folder(sources[1], parent=self.parent): pass
            self.assertIn(busy.name, self.names())  # the oldest, but in use
            self.assertEqual(len(self.names()), 4)
            for source in sources[1:]: source.unlink()
            with run_folder(sources[0], parent=self.parent): self.assertEqual(len(self.names()), 2)

    def test_files_of_others_stay(self):
        (self.parent / "notes").mkdir(parents=True)
        with run_folder(self.source("a"), parent=self.parent): pass
        self.assertIn("notes", self.names())

    def test_a_build_stays_while_its_source_does(self):
        sources = [self.source(name) for name in ("a", "b")]
        with patch.object(run_folders, "KEPT_FOLDERS", 0):
            for source in sources:
                with build_folder(source, parent=self.parent): pass
        self.assertEqual(len(self.names()), 2)
        sources[0].unlink()
        with build_folder(sources[1], parent=self.parent) as folder: self.assertEqual(self.names(), [folder.name])

    def test_a_second_build_waits(self):
        source, order = self.source("a"), []

        def build():
            with build_folder(source, parent=self.parent): order.append("second")
        with build_folder(source, parent=self.parent) as folder:
            thread = threading.Thread(target=build)
            thread.start()
            thread.join(0.3)
            self.assertIsNone(lock(folder))
            order.append("first")
        thread.join(120)
        self.assertEqual(order, ["first", "second"])

    def test_a_large_object_cache_keeps_the_last_build(self):
        source = self.source("a")
        with run_folder(source, parent=self.parent) as folder:
            cache = folder / ".native-cache"
            cache.mkdir()
            for name in ("old.o", "old.c", "new.o", "new.json"): (cache / name).write_bytes(bytes(100))
            (cache / "build.json").write_text(json.dumps({"units": [{"key": "new"}]}))
        for limit, left in ((1000, 5), (100, 3)):
            with patch.object(run_folders, "KEPT_OBJECT_BYTES", limit), run_folder(source, parent=self.parent):
                self.assertEqual(len(list(cache.iterdir())), left)


if __name__ == "__main__":
    unittest.main()
