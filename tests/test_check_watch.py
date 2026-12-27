"""crank check --watch: each round answers as a new crank check does, and nothing that an answer depends on goes unwatched."""
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

import crank  # noqa: E402
from crank_lang.frontend.frontend import _ERROR_INCLUDE_PARSED, _ERROR_TEXT_PARSED, _ESCAPING_PARSED, _TASK_FORMS_PARSED  # noqa: E402
from crank_lang.incremental import module_store  # noqa: E402
from crank_lang.tooling import check_watch  # noqa: E402
from crank_lang.tooling.check_watch import GONE, SETTLES, SWEEP, Closed, Watch, captured  # noqa: E402
from test_module_store import DEEP, MAIN, MIDDLE  # noqa: E402

PRIVATE = MIDDLE + "fn own_helper(a: i32) -> i32 { return a + 1 }\n"
_OPENED = None  # a list while a round is recorded


def _audit(event, arguments):
    if _OPENED is not None and event in {"open", "os.listdir", "os.scandir"} and isinstance(arguments[0], (str, os.PathLike)): _OPENED.append(str(arguments[0]))


sys.addaudithook(_audit)


def ordinary(*words):
    done = subprocess.run([sys.executable, ROOT / "crank", "check", *words], capture_output=True, text=True, timeout=120)
    return done.returncode, json.loads(done.stdout), done.stderr


def without(answer, *names): return {name: held for name, held in answer.items() if name not in {"milliseconds", "functions", *names}}


class Script(Watch):
    """A watch whose time is a list of steps: each look at the files, or pause of settling, does the next one."""

    def __init__(self, test, words, steps, compare=True):
        self.test, self.steps, self.compare, self.rounds, self.spare = test, iter(steps), compare, [], 0
        self.words = ["check", "--watch", "--json", *map(str, words)]
        super().__init__(captured(crank.main, self.words), self.answered, sleep=self.step)

    def step(self, seconds):
        for act in self.steps:
            if act is not None: act()
            return
        self.spare += 1
        if self.spare > SETTLES + SWEEP: raise Closed

    def answered(self, number, changed, watched, status, output, errors):
        answer = json.loads(output)
        self.test.assertIsNone(answer["functions"])
        if self.compare:
            expected_status, expected, expected_errors = ordinary(*self.words[2:])
            self.test.assertEqual((status, list(answer), without(answer), errors),
                                  (expected_status, list(expected), without(expected), expected_errors), f"round {number}")
        self.rounds.append((status, [Path(path).name for path in changed]))
        self.test.assertEqual(number, len(self.rounds))

    def play(self):
        flags = [flag[0] for flag in (_TASK_FORMS_PARSED, _ERROR_TEXT_PARSED, _ERROR_INCLUDE_PARSED, _ESCAPING_PARSED)]
        try: self.run()
        except Closed: return self.rounds
        finally:
            for flag, held in zip((_TASK_FORMS_PARSED, _ERROR_TEXT_PARSED, _ERROR_INCLUDE_PARSED, _ESCAPING_PARSED), flags): flag[0] = held


class WatchTests(unittest.TestCase):
    def setUp(self):
        held = tempfile.TemporaryDirectory()
        self.addCleanup(held.cleanup)
        self.folder = Path(held.name).resolve()
        self.entry = self.folder / "main.crk"
        for name, text in (("deep", DEEP), ("middle", MIDDLE), ("main", MAIN)): (self.folder / f"{name}.crk").write_text(text)

    def write(self, name, text): return lambda: (self.folder / name).write_text(text)
    def remove(self, name): return lambda: (self.folder / name).unlink()

    def replace(self, name, text):
        def act():
            (self.folder / "save.tmp").write_text(text)
            os.replace(self.folder / "save.tmp", self.folder / name)
        return act

    def spaced(self, *acts):
        """Each edit with enough time for its answer; an answer comes before the next look."""
        return [step for act in acts for step in (act, *[None] * (GONE + 3))]

    def test_every_round_answers_as_a_new_check(self):
        fault = PRIVATE.replace("return a + 1", "return missing")
        watch = Script(self, [self.entry], self.spaced(
            self.write("middle.crk", PRIVATE),
            self.write("middle.crk", PRIVATE.replace("a + 1", "a + 2")),
            self.write("deep.crk", DEEP.replace("x: i32) -> i32", "x: i64) -> i64")),
            self.write("deep.crk", DEEP),
            self.write("middle.crk", fault),
            self.write("middle.crk", "pub fn choose( {\n"),
            self.write("middle.crk", PRIVATE + "fn spare() { let x: i32 = 1 }\n"),
            self.write("middle.crk", MIDDLE),
            self.write("main.crk", MAIN + '\nextern "C" fn c_work() -> i32;\n'),
            self.replace("main.crk", MAIN)))
        rounds = watch.play()
        self.assertEqual([status for status, _ in rounds], [0, 0, 0, 1, 0, 1, 1, 0, 0, 1, 0])
        self.assertEqual([changed for _, changed in rounds],
                         [[], *[[f"{name}.crk"] for name in ("middle", "middle", "deep", "deep", "middle", "middle", "middle", "middle", "main", "main")]])

    def test_a_private_edit_is_answered_by_the_store(self):
        entry_checks = []
        def seen(): entry_checks.append(watch.store.rechecked)
        watch = Script(self, [self.entry], [None, self.write("middle.crk", PRIVATE), None, None, None, seen], compare=False)
        self.assertEqual(watch.play(), [(0, []), (0, ["middle.crk"])])
        self.assertEqual([Path(path).name for path in entry_checks[0]], ["middle.crk"])

    def test_a_new_import_whose_file_comes_later(self):
        watch = Script(self, [self.entry], self.spaced(
            self.write("main.crk", MAIN + "import late.{answer}\nfn asks() -> i32 { return answer() }\n"),
            self.write("late.crk", "pub fn answer() -> i32 { return 42 }\n"),
            self.remove("late.crk"),
            self.write("late.crk", "pub fn answer() -> i64 { return 42 }\n"),
            self.write("late.wasm.crk", "pub fn answer() -> i32 { return 42 }\n")))
        self.assertEqual(watch.play(), [(0, []), (1, ["main.crk"]), (0, ["late.crk"]), (1, ["late.crk"]), (1, ["late.crk"]), (1, ["late.wasm.crk"])])

    def test_a_match_on_text(self):
        words = ('pub fn word(t: []u8) -> i32 {\n    match t {\n        "aaa", "x" { return 1 }\n        "abb" { return 2 }\n'
                 '        "acc" { return 3 }\n        _ { return 0 }\n    }\n}\n')
        self.write("words.crk", words)()
        self.entry.write_text('import words.{word}\nfn main() { match "a" { "a" { print(word(view("abb"))) } _ {} } }\n')
        watch = Script(self, [self.entry], self.spaced(
            self.write("words.crk", words.replace('"acc"', '"\\x61bb"')),
            self.write("words.crk", words.replace("return 2", "return 7")),
            self.write("words.crk", words.replace("        _ { return 0 }\n", ""))))
        self.assertEqual(watch.play(), [(0, []), (1, ["words.crk"]), (0, ["words.crk"]), (1, ["words.crk"])])

    def test_a_file_per_target(self):
        (self.folder / "place.native.crk").write_text("pub fn place() -> i32 { return 1 }\n")
        (self.folder / "place.wasm.crk").write_text("pub fn place() -> i32 { return 2 }\n")
        self.entry.write_text("import place.{place}\nfn main() { print(place()) }\n")
        watch = Script(self, [self.entry], self.spaced(
            self.write("place.wasm.crk", "pub fn place() -> i32 { return missing }\n"),
            self.write("place.wasm.crk", "pub fn place() -> i64 { return 2 }\n"),
            self.write("place.wasm.crk", "pub fn place() -> i32 { return 3 }\n")))
        self.assertEqual(watch.play(), [(0, []), (1, ["place.wasm.crk"]), (1, ["place.wasm.crk"]), (0, ["place.wasm.crk"])])

    def test_project_files(self):
        for name in ("one", "two"):
            (self.folder / name).mkdir()
            (self.folder / name / "tool.crk").write_text(f"pub fn tool() -> i32 {{ return {len(name)} }}\n")
        (self.folder / "app").mkdir()
        self.entry = self.folder / "app/main.crk"
        self.entry.write_text('import "lib:tool"\nfn main() { print(tool.tool()) }\n')
        config = '[collections]\nlib = "../{}"\n'
        def lock():
            done = subprocess.run([sys.executable, ROOT / "crank", "lock", self.folder / "app"], capture_output=True, text=True, timeout=120)
            self.assertEqual(done.returncode, 0, done.stderr)
        watch = Script(self, [self.entry], self.spaced(
            self.write("app/crank.toml", config.format("one")), lock,
            self.write("one/tool.crk", "pub fn tool() -> i32 { return 9 }\n"), lock,
            self.write("app/crank.toml", config.format("two")), lock,
            lambda: (self.folder / "app/crank.toml").rename(self.folder / "app/Crank.toml")))
        *rounds, (status, changed) = watch.play()
        self.assertEqual(rounds, [(1, []), (1, ["crank.toml"]), (0, ["crank.lock"]), (1, ["tool.crk"]), (0, ["crank.lock"]),
                                  (1, ["crank.toml"]), (0, ["crank.lock"])])
        # Where case does not matter, crank.toml is still there: under its new name, or as it was.
        self.assertEqual(status, 1)
        self.assertIn([name.lower() for name in changed], [["app", "crank.toml"], ["app"]])

    def test_a_file_that_is_another_one_only_while_it_is_checked(self):
        """middle.crk is right when it is noted and when the check ends, and wrong when the check reads it; or the other way round."""
        wrong, path, note, changed = PRIVATE.replace("return a + 1", "return missing"), self.folder / "middle.crk", check_watch.Files.note, check_watch.Files.changed
        for store in (True, False):
            for held, read, status in ((PRIVATE, wrong, 0), (wrong, PRIVATE, 1)):
                for later in (False, True):
                    with self.subTest(store=store, status=status, later=later):
                        path.write_text(MIDDLE if later else held)
                        turns = iter([lambda: path.write_text(read), lambda: path.write_text(held)])
                        ready = [not later]
                        def noted(files, asked):
                            new = str(asked) not in files.held
                            note(files, asked)
                            if new and ready[0] and Path(asked) == path: next(turns, lambda: None)()
                        def back(files, read=False):
                            # The second turn follows the check that saw the first one.
                            if ready[0] and path.read_text() != held: next(turns, lambda: None)()
                            return changed(files, read)
                        def edit():
                            path.write_text(held)
                            ready[0] = True
                        whole = mock.patch.object(Watch, "stored", lambda watch, file: (None, None))
                        with mock.patch.object(check_watch.Files, "note", noted), mock.patch.object(check_watch.Files, "changed", back):
                            if not store: whole.start()
                            try: rounds = Script(self, [self.entry], self.spaced(edit) if later else []).play()
                            finally:
                                if not store: whole.stop()
                        self.assertEqual([found for found, _ in rounds], [0, status] if later else [status])
                        self.assertIsNone(next(turns, None))

    def test_a_file_that_was_another_one_in_every_check_of_a_round(self):
        """The round answers at last, and the next look asks again."""
        wrong, path, tries = PRIVATE.replace("return a + 1", "return missing"), self.folder / "middle.crk", []
        path.write_text(PRIVATE)
        note = check_watch.Files.note
        def noted(files, asked):
            new = str(asked) not in files.held
            note(files, asked)
            if new and len(tries) < check_watch.RETRIES and Path(asked) == path: path.write_text(wrong)
        real = captured(crank.main, ["check", "--watch", "--json", str(self.entry)])
        def check(stored):
            answer = real(stored)
            tries.append(answer[0])
            if len(tries) <= check_watch.RETRIES: path.write_text(PRIVATE)
            return answer
        watch = Script(self, [self.entry], [], compare=False)
        watch.check = check
        with mock.patch.object(check_watch.Files, "note", noted): rounds = watch.play()
        self.assertEqual(rounds, [(1, []), (0, ["middle.crk"])])

    def test_no_success_for_a_check_overtaken_at_the_retry_limit(self):
        path = self.entry
        answers, reads = [], []

        def check(_):
            check_watch.target_files.asked(path)
            reads.append(path.read_text())
            if len(reads) <= check_watch.RETRIES:
                path.write_text("x" * len(reads))
                return 0, "stale success", ""
            return 1, "", "current error"

        watch = Watch(check, lambda *row: answers.append(row), sleep=lambda _: None)
        watch.round(2, set())
        self.assertEqual(len(reads), check_watch.RETRIES + 1)
        self.assertEqual(answers, [(2, [str(path)], 1, 1, "", "current error")])

    def test_continuous_rewrites_honor_closed_reader(self):
        def check(_):
            check_watch.target_files.asked(self.entry)
            self.entry.write_text(self.entry.read_text() + " ")
            return 0, "stale success", ""

        watch = Watch(check, lambda *row: self.fail("published an overtaken result"),
                      sleep=lambda _: None, closed=lambda: True)
        with self.assertRaises(Closed):
            watch.round(1, set())

    def test_a_folder_and_a_file_with_an_old_stamp_give_one_answer(self):
        # As a rename that only changes case does on Windows: the time of the change is not in the stamp.
        stamp, middle = check_watch.stamp, self.folder / "middle.crk"
        middle.write_text(PRIVATE)
        def act():
            held = middle.stat()
            middle.write_text(PRIVATE.replace("a + 1", "a + 2"))
            os.utime(middle, ns=(held.st_atime_ns, held.st_mtime_ns))
            (self.folder / "Crank.toml").write_text("")
        with mock.patch.object(check_watch, "stamp", lambda path: (seen := stamp(path)) and seen[:-1]):
            rounds = Script(self, [self.entry], self.spaced(act)).play()
        self.assertEqual([status for status, _ in rounds], [0, 1])
        self.assertIn("middle.crk", rounds[1][1])

    def test_the_entry_is_missing_at_first(self):
        self.entry.unlink()
        watch = Script(self, [self.entry], self.spaced(self.write("main.crk", MAIN)))
        self.assertEqual(watch.play(), [(1, []), (0, ["main.crk"])])

    def test_options_of_the_ordinary_check(self):
        for words in (["--strict-unsafe"], ["--target", "wasm"], ["--explain-generics"], ["--check-items"]):
            with self.subTest(words):
                self.write("middle.crk", MIDDLE)()
                watch = Script(self, [*words, self.entry], self.spaced(self.write("middle.crk", "/// Says nothing.\n" + PRIVATE), self.write("middle.crk", "/// See [`nowhere`].\n" + PRIVATE)))
                self.assertEqual(len(watch.play()), 3)

    def test_a_save_in_steps_is_one_change(self):
        text = PRIVATE.replace("a + 1", "a + 3")
        for title, steps in (
                ("gone for a moment", [self.remove("middle.crk"), None, None, self.write("middle.crk", text)]),
                ("emptied first", [self.write("middle.crk", ""), None, None, self.write("middle.crk", text)]),
                ("in parts", [self.write("middle.crk", text[:30]), self.write("middle.crk", text[:60]), self.write("middle.crk", text)])):
            with self.subTest(title):
                self.write("middle.crk", MIDDLE)()
                self.assertEqual(Script(self, [self.entry], [None, *steps]).play(), [(0, []), (0, ["middle.crk"])])

    def test_a_save_without_an_edit_is_no_round(self):
        steps = self.spaced(self.replace("middle.crk", MIDDLE), self.write("deep.crk", DEEP), lambda: (self.folder / "deep.crk").touch(),
                            self.remove("deep.crk"))[:-GONE - 1]
        self.assertEqual(Script(self, [self.entry], [*steps, self.write("deep.crk", DEEP)]).play(), [(0, [])])

    def test_an_edit_with_the_same_size_and_times_is_found(self):
        frozen, real = {}, check_watch.stamp
        def coarse(path): return frozen.setdefault(path, real(path))
        self.addCleanup(setattr, check_watch, "stamp", real)
        check_watch.stamp = coarse
        self.assertEqual(Script(self, [self.entry], [None, self.write("deep.crk", DEEP.replace("return x }", "return y }"))]).play(),
                         [(0, []), (1, ["deep.crk"])])

    def test_an_edit_during_a_check_holds_its_answer_back(self):
        watch = Script(self, [self.entry], [])
        check, texts = watch.check, [MIDDLE.replace("return pick(a, b)", "return missing"), PRIVATE]
        def disturbed(stored):
            answer = check(stored)
            if texts: self.write("middle.crk", texts.pop(0))()
            return answer
        watch.check = disturbed
        self.assertEqual(watch.play(), [(0, [])])

    def test_files_that_never_rest_get_an_answer(self):
        watch, check, count = Script(self, [self.entry], [], compare=False), None, [0]
        check = watch.check
        def disturbed(stored):
            answer = check(stored)
            count[0] += 1
            if count[0] < 5: self.write("middle.crk", MIDDLE + f"// {count[0]}\n")()
            return answer
        watch.check = disturbed
        self.assertEqual(watch.play(), [(0, []), (0, ["middle.crk"])])

    def test_every_file_that_a_check_opens_is_watched(self):
        global _OPENED
        (self.folder / "crank.toml").write_text('[collections]\nlib = "lib"\n[permissions]\nproject = []\nlib = []\n')
        (self.folder / "lib").mkdir()
        (self.folder / "lib/tool.crk").write_text("pub fn tool() -> i32 { return 1 }\n")
        subprocess.run([sys.executable, ROOT / "crank", "lock", self.folder], capture_output=True, check=True, timeout=120)
        for title, text in (("the store answers", MAIN + 'import "lib:tool"\nfn uses() -> i32 { return tool.tool() }\n'),
                            ("the ordinary check answers", MAIN + 'import "lib:tool"\nfn uses() -> i32 { return missing }\n')):
            with self.subTest(title):
                self.entry.write_text(text)
                watch = Script(self, ["--check-items", self.entry], [], compare=False)
                watch.play()  # the imports of the compiler itself are done
                _OPENED = []
                try:
                    with watch.files: watch.check(watch.stored)
                    opened = {path for path in _OPENED if not path.endswith((".py", ".pyc")) and "__pycache__" not in path}
                finally: _OPENED = None
                self.assertIn(str(self.folder / "crank.lock"), opened)
                self.assertEqual(opened - watch.files.held.keys(), set())

    def test_a_session_does_not_keep_modules_of_the_past(self):
        for number in range(5): (self.folder / f"part{number}.crk").write_text(f"pub fn part() -> i32 {{ return {number} }}\n")
        spare, module_store.SPARE_FILES = module_store.SPARE_FILES, 0
        self.addCleanup(setattr, module_store, "SPARE_FILES", spare)
        self.entry.write_text("fn main() { }\n")
        sizes = []
        def seen(): sizes.append((len(watch.store.modules), len(watch.store.files)))
        steps = [step for number in range(5) for step in (self.write("main.crk", f"import part{number}.{{part}}\nfn main() {{ print(part()) }}\n"), None, None, seen)]
        watch = Script(self, [self.entry], [None, *steps])
        self.assertEqual(len(watch.play()), 6)
        self.assertEqual(len({modules for modules, _ in sizes}), 1)
        self.assertLessEqual(max(files for _, files in sizes), 2 * sizes[0][0] + 1)


class CommandTests(unittest.TestCase):
    def setUp(self):
        held = tempfile.TemporaryDirectory()
        self.addCleanup(held.cleanup)
        self.entry = Path(held.name).resolve() / "main.crk"
        self.entry.write_text("fn main() { print(1) }\n")

    def start(self, *options):
        process = subprocess.Popen([sys.executable, ROOT / "crank", "check", "--watch", *options, self.entry], text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(process.wait)
        self.addCleanup(process.stderr.close)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.kill)
        return process

    def test_one_object_per_line(self):
        process = self.start("--json")
        first = json.loads(process.stdout.readline())
        self.entry.write_text("fn main() { print(missing) }\n")
        second = json.loads(process.stdout.readline())
        self.assertEqual((first["ok"], first["round"], first["changed"]), (True, 1, []))
        self.assertEqual((second["ok"], second["round"], second["changed"]), (False, 2, [str(self.entry)]))
        self.assertEqual(without(second, "round", "changed"), without(ordinary("--json", self.entry)[1]))
        self.assertEqual(list(second)[-2:], ["round", "changed"])

    @unittest.skipIf(os.name == "nt", "signals")
    def test_text_and_ctrl_c(self):
        process = self.start()
        lines = [process.stdout.readline() for _ in range(3)]
        self.assertEqual(lines[:2], ["== round 1\n", "Type and access checks passed.\n"])
        self.assertRegex(lines[2], r"^== round 1: ok, watching \d+ paths\n$")
        process.send_signal(signal.SIGINT)
        output, errors = process.communicate(timeout=60)
        self.assertEqual((process.returncode, output), (130, ""))
        self.assertRegex(errors, r"^\[[\d.]+ ms; 0 interpreter steps\]\n$")

    @unittest.skipUnless(hasattr(__import__("select"), "poll"), "the system does not report a closed pipe")
    def test_a_closed_pipe_ends_it_without_an_edit(self):
        process = self.start("--json")
        process.stdout.readline()
        process.stdout.close()
        self.assertEqual((process.wait(timeout=60), process.stderr.read()), (0, ""))

    def test_a_write_to_a_closed_pipe_ends_it(self):
        def command(words, stored): raise BrokenPipeError
        with tempfile.TemporaryFile("w") as output, redirect_stdout(output), redirect_stderr(io.StringIO()):
            self.assertEqual(check_watch.watch(command, [], True), 0)

    def test_a_cache_on_disk_is_refused(self):
        for mode in ("on", "verify"):
            done = subprocess.run([sys.executable, ROOT / "crank", "check", "--watch", "--cache", mode, self.entry], capture_output=True, text=True, timeout=120)
            self.assertEqual((done.returncode, done.stdout), (2, ""))
            self.assertIn("--watch keeps its results in memory; leave out --cache", done.stderr)


if __name__ == "__main__":
    unittest.main()
