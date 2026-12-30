"""crank build --watch: each round leaves what a new crank build makes, and a round that fails leaves the last program."""
from contextlib import redirect_stderr
import io
import json
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import crank  # noqa: E402
from crank_lang.backends.c import backend, native_build  # noqa: E402
from crank_lang.backends.c.native_build import digest_file, host_target  # noqa: E402
from crank_lang.incremental import module_c  # noqa: E402
from crank_lang.tooling import build_watch, check_watch  # noqa: E402
from crank_lang.tooling.build_watch import Rounds  # noqa: E402
from crank_lang.tooling.check_watch import GONE, SETTLES, SWEEP, Closed, captured  # noqa: E402

PROGRAM = host_target().program_name
LIB = "pub fn answer(x: i32) -> i32 {\n    let limit: i32 = 100\n    if x > limit { return limit }\n    return x + 1\n}\n"
MAIN = 'import lib.{answer}\nfn main() { let value: i32 = 41 print(answer(value)) }\ntest "one" { assert_equal(answer(1), 2) }\n'


def ordinary(command, *words):
    done = subprocess.run([sys.executable, ROOT / "crank", command, *words], capture_output=True, text=True, timeout=300)
    return done.returncode, done.stdout, done.stderr


def printed(folder): return subprocess.run([folder / PROGRAM], capture_output=True, text=True, timeout=60).stdout.split()


class Script(Rounds):
    """A watch whose time is a list of steps, as in test_check_watch: each look at the files, or pause, does the next one."""

    def __init__(self, entry, output, steps, *options, incremental=False):
        self.words, self.steps, self.rounds, self.spare = ["build", "--watch", *map(str, options), "-o", str(output), str(entry)], iter(steps), [], 0
        super().__init__(captured(crank.main, self.words), self.answered, sleep=self.step, incremental=incremental)

    def step(self, seconds):
        for act in self.steps:
            if act is not None: act()
            return
        self.spare += 1
        if self.spare > SETTLES + SWEEP: raise Closed

    def answered(self, number, changed, watched, status, output, errors):
        self.rounds.append(SimpleNamespace(status=status, changed=[Path(path).name for path in changed],
                                           output=output, errors=errors, incremental=self.used_incremental))

    def play(self):
        try: self.run()
        except Closed: return self.rounds


class RoundTests(unittest.TestCase):
    def setUp(self):
        held = tempfile.TemporaryDirectory()
        self.addCleanup(held.cleanup)
        self.folder = Path(held.name).resolve()
        self.entry, self.out = self.folder / "main.crk", self.folder / "out"
        self.save("lib.crk", LIB)
        self.save("main.crk", MAIN)
        self.seen = []

    def save(self, name, text): (self.folder / name).write_text(text, encoding="utf-8")
    def write(self, name, text): return lambda: self.save(name, text)
    def look(self): self.seen.append(printed(self.out))

    def spaced(self, *acts):
        """Each edit with enough time for its answer, and then what the program prints."""
        return [step for act in acts for step in (act, *[None] * (GONE + 3), self.look)]

    def play(self, *acts, options=()):
        rounds = Script(self.entry, self.out, self.spaced(*acts), *options).play()
        self.assertTrue(rounds)
        return rounds

    def compare(self, *options):
        fresh = self.folder / "fresh"
        status, _, errors = ordinary("build", "--target", "native", "--native-artifact", "exe", "-o", fresh, *options, self.entry)
        self.assertEqual(status, 0, errors)
        for name in ("module.c", "module.h", "module.json"): self.assertEqual((self.out / name).read_text(), (fresh / name).read_text(), name)
        self.assertEqual({path.name for path in self.out.iterdir()}, {path.name for path in fresh.iterdir()})
        self.assertEqual(printed(self.out), printed(fresh))

    def native_maps(self, output=None):
        output = self.out if output is None else output
        sidecar = json.loads((output / "module.ir.json").read_text())
        # Lowering can give the same Crank declaration different internal names.
        return sorted(sidecar["c_symbols"].values()), sidecar.get("c_debug")

    def test_rounds_leave_what_a_new_build_makes(self):
        for options in ((), ("--release",)):
            with self.subTest(options):
                self.setUp()
                compare = lambda: self.compare(*options)
                rounds = self.play(compare, self.write("lib.crk", LIB.replace("x + 1", "x + 2")), compare,
                                   self.write("lib.crk", LIB.replace("i32", "i64")), self.write("main.crk", MAIN.replace("i32", "i64")), compare,
                                   options=options)
                self.assertEqual([(found.status, found.changed) for found in rounds], [(0, []), (0, ["lib.crk"]), (1, ["lib.crk"]), (0, ["main.crk"])])
                self.assertEqual(self.seen, [["42"], ["43"], ["43"], ["43"], ["42"], ["42"]])
                self.assertIn(str(self.out / PROGRAM), rounds[0].output.splitlines())
                self.assertEqual("".join(found.errors for found in rounds if not found.status), "")

    def test_an_error_is_that_of_a_check_and_the_last_program_stays(self):
        two = LIB.replace("return limit", "return missing").replace("x + 1", "true")
        expected = []
        def check(): expected.append(ordinary("check", self.entry)[2])
        rounds = self.play(self.write("lib.crk", two), check, self.write("lib.crk", "pub fn answer( {\n"), check, self.write("lib.crk", LIB.replace("+ 1", "+ 3")))
        self.assertEqual([found.status for found in rounds], [0, 1, 1, 0])
        self.assertEqual(self.seen, [["42"]] * 4 + [["44"]])
        self.assertEqual(rounds[1].errors.count("error["), 2)
        for found, errors in zip(rounds[1:3], expected, strict=True):
            self.assertEqual(found.errors, "".join(line for line in errors.splitlines(True) if "interpreter steps" not in line))
        self.compare()

    def test_quick_saves_are_one_build_of_the_last_state(self):
        saves = [self.write("lib.crk", LIB.replace("+ 1", f"+ {step}")) for step in range(2, 8)]
        rounds = Script(self.entry, self.out, [*saves, *[None] * 5, self.look]).play()
        self.assertEqual(([found.status for found in rounds], self.seen), ([0, 0], [["48"]]))

    def test_a_save_during_a_build(self):
        real, late = backend._build_artifacts, []
        installed, install = [], Rounds.install
        def edit():
            self.save("lib.crk", LIB.replace("+ 1", "+ 4"))
            late.append(self.write("lib.crk", LIB.replace("+ 1", "+ 5")))
        def compile_slowly(*arguments, **options):
            result = real(*arguments, **options)
            if late: late.pop()()
            return result
        def seen(watch, staged, output):
            result = install(watch, staged, output)
            installed.append(printed(self.out))
            return result
        with mock.patch.object(backend, "_build_artifacts", compile_slowly), mock.patch.object(Rounds, "install", seen):
            rounds = self.play(edit)
        self.assertEqual([found.status for found in rounds], [0, 0])
        self.assertEqual(installed, [["42"], ["46"]])  # never the program of the state between

    @unittest.skipUnless(sys.platform == "linux", "ELF link dependencies from the Linux driver")
    def test_comment_save_keeps_a_link_and_a_changed_body_relinks(self):
        watch = Script(self.entry, self.out, [], "--scalar", "--build-facts", incremental=True)
        links, traced = [], []
        run = backend.compiler_process.run
        select = native_build.staged_elf_linker

        def observe_trace(*args):
            traced.append(select(*args))
            return traced[-1]

        def observe(command, **options):
            if "-o" in command and Path(command[command.index("-o") + 1]).name == PROGRAM:
                links.append(command)
            return run(command, **options)

        def save(number, text):
            self.save("main.crk", text)
            watch.round(number, {str(self.entry)} if number > 1 else set())
            current = watch.rounds[-1]
            self.assertEqual((current.status, current.incremental), (0, True), current.errors)
            self.assertIn(digest_file(self.entry), json.loads((self.out / "build.json").read_text())["inputs"].values())
            return printed(self.out)

        with (mock.patch.object(backend.compiler_process, "run", observe),
              mock.patch.object(native_build, "staged_elf_linker", observe_trace),
              mock.patch.object(native_build, "LINK_MARGIN", 0)):
            self.assertEqual(save(1, MAIN), ["42"])
            self.assertEqual(len(traced), 1)
            # Some linkers reject --dependency-file and need a second call
            # without it. They cannot leave a receipt for the next save.
            attempts = len(links)
            self.assertIn(attempts, (1, 2))
            if attempts == 2:
                self.assertTrue(any(word.startswith("--dependency-file=") for word in links[0]))
                self.assertFalse(any(word.startswith("--dependency-file=") for word in links[1]))
            reusable = traced[0] is not None and attempts == 1
            self.assertEqual((self.out / ".native-cache" / "link-program.json").is_file(), reusable)
            self.assertEqual(save(2, MAIN + "// editorial change\n"), ["42"])
            self.assertEqual(len(links), attempts if reusable else 2 * attempts)
            self.assertEqual(save(3, MAIN.replace("41", "40")), ["41"])
            self.assertEqual(len(links), 2 * attempts if reusable else 3 * attempts)
        self.compare("--scalar", "--build-facts")

    @unittest.skipUnless(sys.platform == "linux", "the incremental compiler is experimental on Linux")
    def test_selected_runtime_header_rebuilds_without_a_source_edit(self):
        runtime = self.folder / "runtime"
        shutil.copytree(backend.runtime_files.ROOT, runtime)
        header = runtime / "c_runtime.h"
        original = header.read_bytes()
        options = ("--scalar", "--build-facts")
        watch = Script(self.entry, self.out, [], *options, incremental=True)
        facts = self.out / "build.json"

        def build(number, changed):
            watch.round(number, changed)
            report = watch.rounds[-1]
            self.assertEqual((report.status, report.incremental), (0, True), report.errors)
            self.assertEqual(printed(self.out), ["42"])
            self.assertEqual(json.loads(facts.read_text())["inputs"]["runtime:c_runtime.h"], digest_file(header))
            return (self.out / "module.c").read_bytes()

        with mock.patch.object(backend.runtime_files, "ROOT", runtime):
            initial = build(1, set())
            header.write_bytes(original + b"\n/* changed runtime */\n")
            changed = build(2, watch.wait())
            self.assertEqual(watch.rounds[-1].changed, [header.name])
            self.assertNotEqual(initial, changed)
            self.assertIn(b"changed runtime", changed)
            previous = facts.read_bytes()
            header.unlink()
            watch.round(3, watch.wait())
            self.assertEqual(watch.rounds[-1].status, 1)
            self.assertIn(header.name, watch.rounds[-1].errors)
            self.assertEqual(printed(self.out), ["42"])
            self.assertEqual(facts.read_bytes(), previous)
            self.assertEqual((self.out / "module.c").read_bytes(), changed)
            header.write_bytes(original)
            self.assertEqual(build(4, watch.wait()), initial)
        self.compare(*options)

    @unittest.skipUnless(sys.platform == "linux", "the incremental compiler is experimental on Linux")
    def test_incremental_rounds_reuse_c_and_recover_from_source_and_link_errors(self):
        self.save("main.crk", MAIN + "fn spare() -> i32 { return 7 }\n")
        lib = self.folder / "lib.crk"
        steps = self.spaced(self.write("lib.crk", LIB.replace("+ 1", "+ 2")),
                            self.write("lib.crk", LIB.replace("x + 1", "missing")),
                            self.write("lib.crk", LIB.replace("+ 1", "+ 3")),
                            self.write("lib.crk", LIB.replace("+ 1", "+ 4")))
        options = ("--release", "--no-native-simd")
        watch = Script(self.entry, self.out, steps, *options, incremental=True)
        real = backend._link_reusing

        def link(*arguments, **options):
            if "+ 3" in lib.read_text():
                raise subprocess.CalledProcessError(1, "clang", stderr="linker: simulated failure")
            return real(*arguments, **options)

        with mock.patch.object(backend, "_link_reusing", link), mock.patch.dict(module_c.REASONS, clear=True):
            rounds = watch.play()
            self.assertGreater(module_c.REASONS["kept"], 0)
        self.assertEqual([(found.status, found.incremental) for found in rounds],
                         [(0, True), (0, True), (1, False), (1, True), (0, True)])
        self.assertIn("Unknown name 'missing'", rounds[2].errors)
        self.assertEqual(rounds[3].errors.strip(), "linker: simulated failure")
        self.assertEqual(self.seen, [["43"], ["43"], ["43"], ["45"]])
        self.compare(*options)
        symbols, debug = self.native_maps()
        self.assertTrue(symbols)
        self.assertIsNone(debug)
        self.assertEqual((symbols, debug), self.native_maps(self.folder / "fresh"))

    @unittest.skipUnless(sys.platform == "linux", "the incremental compiler is experimental on Linux")
    def test_executable_export_edit_failure_and_recovery(self):
        fixture = ROOT / "tests" / "fixtures" / "session_aggregates"
        for path in fixture.glob("*.crk"):
            shutil.copyfile(path, self.folder / path.name)
        original = self.entry.read_text()
        edited = original.replace("return value + 1", "return value + 2")
        self.assertNotEqual(edited, original)
        options = ("--scalar", "--build-facts")
        watch = Script(self.entry, self.out, [], *options, incremental=True)

        def result(folder):
            run = subprocess.run([folder / PROGRAM], capture_output=True, timeout=60)
            return run.returncode, run.stdout, run.stderr

        def build(number, text, valid=True):
            self.entry.write_text(text)
            watch.round(number, {str(self.entry)} if number > 1 else set())
            report = watch.rounds[-1]
            self.assertEqual((report.status, report.incremental), (0, True) if valid else (1, False), report.errors)
            if valid:
                facts = json.loads((self.out / "build.json").read_text())
                self.assertEqual(facts["inputs"]["main.crk"], digest_file(self.entry))
                self.assertEqual(facts["outputs"][PROGRAM], digest_file(self.out / PROGRAM))
            else:
                self.assertIn("E101", report.errors)
            return result(self.out)

        initial = build(1, original)
        updated = build(2, edited)
        self.assertNotEqual(initial, updated)
        before = {name: digest_file(self.out / name) for name in (PROGRAM, "module.h", "build.json")}
        self.assertEqual(build(3, edited.replace("return value + 2", "return missing"), False), updated)
        self.assertEqual(before, {name: digest_file(self.out / name) for name in before})
        self.assertEqual(build(4, original), initial)
        self.compare(*options)
        fresh = self.folder / "fresh"
        self.assertEqual(result(fresh), initial)
        self.assertEqual((self.out / "module.hpp").read_bytes(), (fresh / "module.hpp").read_bytes())

    @unittest.skipUnless(sys.platform == "linux", "the incremental compiler is experimental on Linux")
    def test_executable_export_layout_edit_validation_and_repair(self):
        original = '''extern "C" type Point { value: i32 }
error Status { Empty }

export extern "C" fn bump(points: mut []Point) {
    for mut point in points { point.value += 1 }
}

export extern "C" fn pick(points: []Point) -> Status!Point {
    if points.len == 0 { fail Status.Empty }
    return points[0]
}

fn main() {
    mut points = [1]Point { Point { value: 7 } }
    bump(mut points)
    let first = pick(points) catch return
    print(first.value)
}
'''
        edited = original.replace("value: i32", "value: i64").replace("+= 1", "+= 2")
        invalid = edited + 'export extern "C" fn ignore_bits(bits: []bool) {}\n'
        options = ("--scalar", "--build-facts")
        watch = Script(self.entry, self.out, [], *options, incremental=True)

        def build(number, source, valid=True):
            self.entry.write_text(source)
            watch.round(number, {str(self.entry)} if number > 1 else set())
            report = watch.rounds[-1]
            self.assertEqual((report.status, report.incremental), (0, True) if valid else (1, False), report.errors)
            if valid:
                facts = json.loads((self.out / "build.json").read_text())
                self.assertEqual(facts["inputs"]["main.crk"], digest_file(self.entry))
                self.assertEqual(facts["outputs"][PROGRAM], digest_file(self.out / PROGRAM))
            else:
                self.assertIn("E325", report.errors)
                self.assertIsNone(watch.store)

        build(1, original)
        self.assertEqual(printed(self.out), ["8"])
        initial = (self.out / "module.h").read_bytes()
        store = watch.store
        build(2, edited)
        self.assertIs(watch.store, store)
        self.assertNotEqual(initial, (self.out / "module.h").read_bytes())
        self.assertEqual(printed(self.out), ["9"])
        self.compare(*options)
        self.assertEqual((self.out / "module.hpp").read_bytes(), (self.folder / "fresh/module.hpp").read_bytes())
        outputs = (PROGRAM, "module.c", "module.h", "module.hpp", "module.json", "build.json")
        before = {name: digest_file(self.out / name) for name in outputs}
        build(3, invalid, valid=False)
        self.assertEqual(before, {name: digest_file(self.out / name) for name in outputs})
        self.assertEqual(printed(self.out), ["9"])
        build(4, original)
        self.assertEqual(initial, (self.out / "module.h").read_bytes())
        self.assertEqual(printed(self.out), ["8"])
        self.compare(*options)

    @unittest.skipUnless(sys.platform == "linux", "the incremental compiler is experimental on Linux")
    def test_incremental_native_object_reuse_matches_a_fresh_build(self):
        lib = self.folder / "lib.crk"
        options = ("--scalar", "--build-facts")
        watch = Script(self.entry, self.out, [], *options, incremental=True)

        def build(number, changed, expected):
            watch.round(number, changed)
            report = watch.rounds[-1]
            self.assertEqual((report.status, report.incremental), (0, True), report.errors)
            self.assertEqual(printed(self.out), [expected])
            facts = json.loads((self.out / "build.json").read_text())
            self.assertEqual(facts["inputs"]["lib.crk"], digest_file(lib))
            self.assertEqual(facts["outputs"][PROGRAM], digest_file(self.out / PROGRAM))
            receipt = json.loads((self.out / ".native-cache" / "build.json").read_text())
            return {unit["module"]: unit for unit in receipt["units"]}

        with mock.patch.dict(os.environ, {"CRANK_NATIVE_OBJECT_CACHE": "", "UNI_NATIVE_JOBS": "1"}):
            cold = build(1, set(), "42")
            edited_module = "module:" + str(lib)
            self.assertIn(edited_module, cold)
            self.assertIn("runtime", cold)
            self.assertFalse(any(unit["reused"] for unit in cold.values()))

            cold_maps = self.native_maps()
            answer, = [symbol for symbol, debug in cold_maps[1]["functions"].items()
                       if debug["name"] == "lib::answer"]
            self.assertIn(answer, cold_maps[0])
            self.assertEqual(cold_maps[1]["functions"][answer]["line"], 1)

            # Move the declaration without changing its IR body. Cached code
            # must still report the new source location to the debugger.
            self.save("lib.crk", "\n" + LIB)
            build(2, {str(lib)}, "42")
            self.compare(*options)
            moved = self.native_maps()
            self.assertEqual(moved, self.native_maps(self.folder / "fresh"))
            self.assertEqual(moved[0], cold_maps[0])
            self.assertEqual(moved[1]["functions"][answer]["line"], 2)

            self.save("lib.crk", "\n" + LIB.replace("x + 1", "x + 2"))
            edited = build(3, {str(lib)}, "43")
            self.assertEqual(edited.keys(), cold.keys())
            for name, unit in edited.items():
                self.assertEqual(unit["reused"], name != edited_module, name)
                self.assertEqual(unit["key"] == cold[name]["key"], unit["reused"], name)
            self.compare(*options)
            edited_symbols, edited_debug = self.native_maps()
            self.assertEqual((edited_symbols, edited_debug), self.native_maps(self.folder / "fresh"))
            self.assertEqual(edited_symbols, cold_maps[0])
            answer_debug = edited_debug["functions"][answer]
            self.assertEqual((answer_debug["file"], answer_debug["line"]), ("lib.crk", 2))
            self.assertEqual([(binding["name"], binding["line"]) for binding in answer_debug["bindings"]],
                             [("x", 2), ("limit", 3)])
            layouts = "module.layouts.json"
            self.assertEqual((self.out / layouts).read_bytes(),
                             (self.folder / "fresh" / layouts).read_bytes())

            self.save("lib.crk", LIB)
            reverted = build(4, {str(lib)}, "42")
            self.assertEqual(self.native_maps(), cold_maps)
            self.assertEqual(reverted.keys(), cold.keys())
            for name, unit in reverted.items():
                self.assertTrue(unit["reused"], name)
                self.assertEqual(unit["key"], cold[name]["key"], name)

    @unittest.skipUnless(sys.platform == "linux", "the incremental compiler is experimental on Linux")
    def test_a_cross_module_deadline_rebuilds_with_the_whole_program(self):
        self.save("observe.crk", "pub fn observe(clock: time.Clock, cancel: task.Cancel) -> task.Error!i64 {\n"
                  "    let start = time.now(clock)\n"
                  "    while time.as_nanos(time.now(clock) - start) < 70000000 {}\n"
                  "    try task.check(cancel)\n"
                  "    return 7\n"
                  "}\n")
        main = ('import observe.{observe}\n'
                'fn main(host: Host) -> task.Error!void {\n'
                '    let clock = time.monotonic(host)\n'
                '    try task_scope tasks = task.scope(task.sequential(), task.Policy.join_all) {\n'
                '        let cancel = task.cancel_token(tasks)\n'
                '        let a = try spawn tasks, observe(clock, cancel)\n'
                '        print(task.join(move a) catch -3)\n'
                '    }\n'
                '}\n')
        self.save("main.crk", main)
        deadline = main.replace("        let a =", "        time.cancel_after(tasks, clock, time.from_millis(40))\n        let a =")
        fresh = self.folder / "fresh"
        main_map = []

        def compare_fallback_maps():
            status, _, errors = ordinary("build", "--target", "native", "--native-artifact", "exe",
                                         "--scalar", "-o", fresh, self.entry)
            self.assertEqual(status, 0, errors)
            maps = self.native_maps()
            self.assertEqual(maps, self.native_maps(fresh))
            main_map.extend(debug for debug in maps[1]["functions"].values() if debug["name"] == "main")

        saves = self.spaced(self.write("main.crk", deadline))
        saves += [compare_fallback_maps, *self.spaced(self.write("main.crk", main))]
        watch = Script(self.entry, self.out, saves, "--scalar", incremental=True)
        rounds = watch.play()
        self.assertEqual([(found.status, found.incremental) for found in rounds], [(0, True), (0, False), (0, True)])
        self.assertEqual(self.seen, [["-3"], ["7"]])
        fallback_main, = main_map
        self.assertEqual((fallback_main["file"], fallback_main["line"]), ("main.crk", 2))

    @unittest.skipUnless(sys.platform == "linux", "the incremental compiler is experimental on Linux")
    def test_unused_core_arena_code_does_not_change_incremental_native_output(self):
        self.save("main.crk", 'import "core:dir"\nimport "core:fs"\n'
                  'fn main(host: Host) -> fs.Error!void {\n    try dir.sync(host.files)\n    print(1)\n}\n')
        options = ("--scalar", "--build-facts")
        watch = Script(self.entry, self.out, [], *options, incremental=True)
        watch.round(1, set())
        self.assertEqual([(found.status, found.incremental) for found in watch.rounds], [(0, True)])
        self.compare(*options)
        self.assertEqual((self.out / PROGRAM).read_bytes(), (self.folder / "fresh" / PROGRAM).read_bytes())

    @unittest.skipUnless(sys.platform == "linux", "the incremental compiler is experimental on Linux")
    def test_incremental_build_discards_a_save_changed_during_linking_with_the_same_stamp(self):
        watch = Script(self.entry, self.out, [], incremental=True)
        lib = self.folder / "lib.crk"
        real, stamp, install = backend._build_artifacts, check_watch.stamp, watch.install
        installed, saves = [], [LIB.replace("+ 1", "+ 3")]

        def delayed(*arguments, **options):
            result = real(*arguments, **options)
            if saves: lib.write_text(saves.pop())
            return result

        def observed(staged, output):
            result = install(staged, output)
            installed.append(printed(self.out))
            return result

        watch.round(1, set())
        lib.write_text(LIB.replace("+ 1", "+ 2"))
        with (mock.patch.object(backend, "_build_artifacts", delayed), mock.patch.object(watch, "install", observed),
              mock.patch.object(check_watch, "stamp", lambda path: (seen := stamp(path)) and seen[:4])):
            watch.round(2, {str(lib)})
        self.assertEqual(installed, [["44"]])
        self.assertEqual([(found.status, found.incremental) for found in watch.rounds], [(0, True), (0, True)])
        self.compare()

    @unittest.skipUnless(sys.platform == "linux", "the incremental compiler is experimental on Linux")
    def test_incremental_build_discards_a_program_when_a_source_is_deleted_during_linking(self):
        watch = Script(self.entry, self.out, [], incremental=True)
        lib = self.folder / "lib.crk"
        real = backend._link_reusing

        def delayed(*arguments, **options):
            result = real(*arguments, **options)
            lib.unlink()
            return result

        watch.round(1, set())
        previous_c = (self.out / "module.c").read_bytes()
        lib.write_text(LIB.replace("+ 1", "+ 2"))
        with mock.patch.object(backend, "_link_reusing", delayed): watch.round(2, {str(lib)})
        self.assertEqual([found.status for found in watch.rounds], [0, 1])
        status, _, errors = ordinary("build", "--target", "native", "--native-artifact", "exe", self.entry)
        self.assertEqual((status, watch.rounds[-1].errors), (1, errors))
        self.assertEqual((self.out / "module.c").read_bytes(), previous_c)
        self.assertEqual(printed(self.out), ["42"])

        lib.write_text(LIB.replace("+ 1", "+ 3"))
        watch.round(3, {str(lib)})
        self.assertEqual(watch.rounds[-1].status, 0)
        self.assertEqual(printed(self.out), ["44"])

    def test_a_source_that_is_another_one_only_while_it_is_read(self):
        note, turns = check_watch.Files.note, []
        def noted(files, path):
            new = str(path) not in files.held
            note(files, path)
            if new and Path(path).name == "lib.crk" and not turns:
                turns.append(path)
                self.save("lib.crk", LIB.replace("+ 1", "+ 2"))
        real = Rounds.install
        def back(watch, staged, output):
            if len(turns) == 1:
                turns.append(output)
                self.save("lib.crk", LIB)
            return real(watch, staged, output)
        with mock.patch.object(check_watch.Files, "note", noted), mock.patch.object(Rounds, "install", back): rounds = self.play(lambda: None)
        self.assertEqual(([found.status for found in rounds], self.seen[0]), ([0], ["42"]))

    def test_two_saves_that_the_stamp_does_not_tell_apart(self):
        """The next round, for another file, builds the second one too; a look that reads the files may find it once more."""
        def edit():
            self.save("lib.crk", LIB.replace("+ 1", "+ 2"))
            self.save("main.crk", MAIN + "\n")
        stamp = check_watch.stamp
        with mock.patch.object(check_watch, "stamp", lambda path: (seen := stamp(path)) and seen[:4]): rounds = self.play(edit, self.look)
        self.assertEqual(({found.status for found in rounds}, self.seen[0]), ({0}, ["43"]))

    def test_a_deleted_and_a_moved_source(self):
        def move(): os.replace(self.folder / "lib.crk", self.folder / "other.crk")
        rounds = self.play((self.folder / "lib.crk").unlink, self.write("lib.crk", LIB), move, self.write("main.crk", MAIN.replace("import lib", "import other")),
                           self.entry.unlink, self.write("main.crk", MAIN.replace("import lib", "import other").replace("41", "7")))
        self.assertEqual([found.status for found in rounds], [0, 1, 0, 1, 0, 1, 0])
        self.assertEqual(self.seen, [["42"]] * 5 + [["8"]])

    def test_a_header_an_object_and_the_configuration(self):
        def compiled(value):
            self.save("work.c", f"int c_work(void) {{ return {value}; }}\n")
            subprocess.run(["clang", "-c", *(() if os.name == "nt" else ("-fPIC",)), "work.c", "-o", "work.o"], cwd=self.folder, check=True, timeout=120)
        compiled(5)
        self.save("inner.h", "int c_work(void);\n")
        self.save("work.h", '#include "inner.h"\n')
        self.save("main.crk", 'extern "C" fn c_work() -> i32;\nfn main() { unsafe { print(c_work()) } }\n')
        (self.folder / "crank.toml").write_text('[build]\nprofile = "hosted"\n')
        rounds = self.play(self.write("inner.h", "long long c_work(void);\n"), self.write("inner.h", "int c_work(void); /* again */\n"), lambda: compiled(6),
                           self.write("crank.toml", '[build]\nprofile = "none"\n'), self.write("crank.toml", '[build]\nmemory-limit = "1MiB"\n'),
                           options=("--foreign-object", self.folder / "work.o", "--foreign-header", self.folder / "work.h"))
        self.assertEqual([(found.status, found.changed) for found in rounds],
                         [(0, []), (1, ["inner.h"]), (0, ["inner.h"]), (0, ["work.o"]), (1, ["crank.toml"]), (0, ["crank.toml"])])
        self.assertIn("E213", rounds[1].errors)
        self.assertEqual(self.seen, [["5"], ["5"], ["6"], ["6"], ["6"]])
        self.assertIn("UNI_MEMORY_LIMIT", (self.out / "module.c").read_text())

    def test_foreign_inputs_are_checked_even_when_stamps_match(self):
        stamp = check_watch.stamp
        for kind in ("foreign_object", "foreign_bitcode", "foreign_header"):
            with self.subTest(kind=kind):
                path = self.folder / "work"
                path.write_bytes(b"one")
                args = SimpleNamespace(foreign_object=[], foreign_bitcode=[], foreign_header=[], link_library=[], profile="hosted")
                getattr(args, kind).append(path)
                watch = Rounds(None, None)
                with (mock.patch.object(check_watch, "stamp", lambda file: stamp(file)[:4]),
                      mock.patch.object(watch, "_included", return_value=())):
                    with watch.files: watch.note_inputs(args)
                    self.assertFalse(watch.changed_during_round())
                    path.write_bytes(b"two")
                    self.assertEqual(set(watch.changed_during_round()), {str(path)})

    @unittest.skipUnless(sys.platform == "linux", "directory symlinks and POSIX path resolution")
    def test_watch_follows_the_parent_of_the_selected_foreign_object_directory(self):
        for name in ("one", "two"):
            (self.folder / name / "lib").mkdir(parents=True)
            (self.folder / name / "work.o").write_bytes(b"same")
        link = self.folder / "current"
        link.symlink_to("one/lib")
        obj = link / ".." / "work.o"
        args = SimpleNamespace(foreign_object=[obj], foreign_bitcode=[], foreign_header=[], link_library=[], profile="hosted")
        watch = Rounds(None, None)
        with watch.files: watch.note_inputs(args)
        self.assertFalse(watch.changed_during_round())
        link.unlink()
        link.symlink_to("two/lib")
        self.assertEqual(set(watch.changed_during_round()), {str(obj)})
        with watch.files: watch.note_inputs(args)
        self.assertEqual(watch.files.held[str(obj)][1][1], str(self.folder / "two/work.o"))
        self.assertFalse(watch.changed_during_round())

    @unittest.skipUnless(sys.platform == "linux", "Linux driver library lookup")
    def test_watch_rechecks_the_library_selected_by_the_driver(self):
        path = self.folder / "libc.so"
        path.write_bytes(b"one")
        args = SimpleNamespace(foreign_object=[], foreign_bitcode=[], foreign_header=[], link_library=["c"], profile="hosted")
        item = SimpleNamespace(name="c", soname=[], version="1", license="test")
        library = SimpleNamespace(name="project", inputs=SimpleNamespace(systems=[item]))
        for manifest in (False, True):
            with self.subTest(manifest=manifest), mock.patch.object(native_build, "run", return_value=SimpleNamespace(stdout=str(path))):
                def resolve():
                    if manifest: return native_build.c_input_systems([library], "clang", watch.library_paths)
                    return native_build.link_library_inputs(args.link_library, "clang", watch.library_paths)

                watch = Rounds(None, None)
                path.write_bytes(b"one")
                with watch.files:
                    if not manifest: watch.note_inputs(args)
                    initial, = resolve()
                self.assertFalse(watch.changed_during_round())
                if manifest:
                    replacement = self.folder / "replacement"
                    replacement.write_bytes(b"two")
                    replacement.replace(path)
                    self.assertEqual(set(watch.changed_during_round()), {str(path)})
                else:
                    path.write_bytes(b"two")
                    with mock.patch.object(check_watch, "stamp", return_value=watch.files.held[str(path)][0]):
                        self.assertEqual(set(watch.changed_during_round()), {str(path)})
                watch.files.forget([str(path)])
                with watch.files: current, = resolve()
                self.assertNotEqual(initial["sha256"], current["sha256"])
                self.assertEqual([current], resolve())
                self.assertFalse(watch.changed_during_round())
                if manifest:
                    from crank_lang.frontend.frontend import Fault
                    library.token = None
                    path.unlink()
                    with mock.patch.object(native_build, "run", return_value=SimpleNamespace(stdout=path.name)):
                        with watch.files, self.assertRaises(Fault) as failed:
                            resolve()
                    self.assertEqual(failed.exception.diagnostic.code, "E824")
                    path.write_bytes(b"restored")
                    self.assertEqual(set(watch.files.changed()), {str(path)})

    @unittest.skipUnless(sys.platform == "linux", "Linux driver library lookup")
    def test_driver_remembers_the_missing_shared_library_even_with_an_archive_fallback(self):
        shared, archive = self.folder / "libwork.so", self.folder / "libwork.a"
        shared.write_bytes(b"first")
        archive.write_bytes(b"fallback")

        def lookup(command, **options):
            name = command[-1].split("=")[1]
            path = self.folder / name
            return SimpleNamespace(stdout=str(path) if path.exists() else name)

        watch = Rounds(None, None)
        with mock.patch.object(native_build, "run", lookup):
            def resolve():
                with watch.files:
                    selected, = native_build.link_library_inputs(["work"], "clang", watch.library_paths)
                    return Path(selected["path"])

            self.assertEqual(resolve(), shared)
            shared.unlink()
            self.assertEqual(resolve(), archive)
            shared.write_bytes(b"second")
            self.assertEqual(set(watch.files.changed()), {str(shared)})
            self.assertEqual(resolve(), shared)
            archive.unlink()
            self.assertFalse(watch.files.changed())

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("clang"), "Linux shared library input")
    def test_removed_shared_library_keeps_previous_executable_and_relinks_after_repair(self):
        self.save("main.crk", 'extern "C" fn c_work() -> i32;\nfn main() { unsafe { print(c_work()) } }\n')
        clang = shutil.which("clang")
        driver = self.folder / "clang"
        driver.write_text(f'#!/bin/sh\nexec "{clang}" -Wno-unused-command-line-argument -B"{self.folder}" -L"{self.folder}" "$@"\n')
        driver.chmod(0o755)
        link = self.folder / "libcrank_watch_work.so"

        def select(value):
            # Keep each SONAME available so we can actually run the last
            # published executable while the linker's name is missing.
            version = f"{link.name}.{value}"
            subprocess.run([clang, "-shared", "-fPIC", f"-Wl,-soname,{version}", "-x", "c", "-", "-o", version],
                           cwd=self.folder, input=f"int c_work(void) {{ return {value}; }}\n",
                           text=True, check=True, timeout=30)
            link.symlink_to(version)

        options = ("--link-library", "crank_watch_work")
        receipt = self.out / "module.native.json"
        with mock.patch.dict(os.environ, PATH=f'{self.folder}{os.pathsep}{os.environ["PATH"]}',
                             LD_LIBRARY_PATH=str(self.folder)):
            select(5)
            watch = Script(self.entry, self.out, [], *options, incremental=True)
            watch.round(1, set())
            self.assertEqual(watch.rounds[0].status, 0, watch.rounds[0].errors)
            self.assertEqual(printed(self.out), ["5"])
            previous = receipt.read_bytes()
            link.unlink()
            self.assertIn(str(link), watch.files.changed())
            watch.round(2, {str(link)})
            status, _, errors = ordinary("build", "--target", "native", "--native-artifact", "exe",
                                         "-o", self.folder / "fresh", *options, self.entry)
            self.assertIn("the linker finds no libcrank_watch_work.so", errors)
            self.assertEqual((status, watch.rounds[1].errors), (1, errors))
            self.assertEqual(receipt.read_bytes(), previous)
            self.assertEqual(printed(self.out), ["5"])

            select(7)
            changes = set(watch.files.changed())
            self.assertIn(str(link), changes)
            watch.round(3, changes)
            self.assertEqual([(r.status, r.incremental) for r in watch.rounds], [(0, True), (1, True), (0, True)])
            self.assertEqual(printed(self.out), ["7"])
            self.compare(*options)
            record, = json.loads(receipt.read_text())["link_libraries"]
            self.assertEqual(record["sha256"], digest_file(link))
            self.assertEqual(record["resolved_path"], str(link.resolve()))
            self.assertEqual([record], json.loads((self.folder / "fresh" / receipt.name).read_text())["link_libraries"])

    @unittest.skipUnless(sys.platform == "linux", "the incremental compiler is experimental on Linux")
    def test_foreign_object_replaced_after_linking_preserves_the_previous_build_and_recovers(self):
        self.save("main.crk", 'extern "C" fn c_work() -> i32;\nfn main() { unsafe { print(c_work()) } }\n')
        (self.folder / "actual/lib").mkdir(parents=True)
        (self.folder / "current").symlink_to("actual/lib")
        obj = self.folder / "current" / ".." / "work.o"
        options = ("--foreign-object", obj)
        watch = Script(self.entry, self.out, [], *options, incremental=True)

        def compile_object(value):
            self.save("work.c", f"int c_work(void) {{ return {value}; }}\n")
            subprocess.run(["clang", "-fPIC", "-c", "work.c", "-o", "actual/work.o"],
                           cwd=self.folder, check=True, timeout=30)

        compile_object(5)
        watch.round(1, set())
        self.assertEqual(printed(self.out), ["5"])
        receipt = self.out / "module.native.json"
        previous = receipt.read_bytes()
        compile_object(6)
        install, stamp = watch.install, check_watch.stamp

        def replace_before_install(staged, output):
            obj.write_bytes(bytes(obj.stat().st_size))
            return install(staged, output)

        with (mock.patch.object(watch, "install", replace_before_install),
              mock.patch.object(check_watch, "stamp", lambda path: stamp(path)[:4] if Path(path) == obj else stamp(path))):
            watch.round(2, {str(obj)})
        status, _, errors = ordinary("build", "--target", "native", "--native-artifact", "exe", *options, self.entry)
        self.assertEqual((status, watch.rounds[1].errors), (1, errors))
        self.assertEqual(printed(self.out), ["5"])
        self.assertEqual(receipt.read_bytes(), previous)

        compile_object(7)
        watch.round(3, {str(obj)})
        self.assertEqual([(r.status, r.incremental) for r in watch.rounds], [(0, True), (1, True), (0, True)])
        self.assertEqual(printed(self.out), ["7"])
        self.compare(*options)
        record, = json.loads(receipt.read_text())["foreign_objects"]
        self.assertEqual(record["sha256"], digest_file(obj))
        self.assertEqual([record], json.loads((self.folder / "fresh" / receipt.name).read_text())["foreign_objects"])

    @unittest.skipUnless(sys.platform == "linux" and all(shutil.which(tool) for tool in
                         ("clang", "ld.lld", "llvm-bcanalyzer")), "requires Linux and LLVM ThinLTO tools")
    def test_foreign_bitcode_edits_reuse_checked_modules_and_relink(self):
        self.save("main.crk", 'extern "C" fn c_work() -> i32;\nfn main() { unsafe { print(c_work()) } }\n')
        bitcode = self.folder / "work.bc"

        def compile_bitcode(value):
            self.save("work.c", f"int c_work(void) {{ return {value}; }}\n")
            subprocess.run(["clang", "-O3", "-fPIC", "-flto=thin", "-c", "work.c", "-o", "next.bc"],
                           cwd=self.folder, check=True, capture_output=True, timeout=30)
            (self.folder / "next.bc").replace(bitcode)
            return digest_file(bitcode)

        def recorded_digest(folder):
            receipt = json.loads((folder / "module.native.json").read_text())
            self.assertEqual(receipt["native_lto"], "thin")
            record, = receipt["foreign_bitcode"]
            self.assertEqual(record["resolved_path"], str(bitcode))
            return record["sha256"]

        initial = compile_bitcode(5)
        options = ("--release", "--native-lto", "thin", "--foreign-bitcode", bitcode)
        retained = []
        steps = self.spaced(lambda: bitcode.write_bytes(b"invalid bitcode"))
        steps.append(lambda: retained.append(recorded_digest(self.out)))
        steps.extend(self.spaced(lambda: compile_bitcode(6)))
        rounds = Script(self.entry, self.out, steps, "--target", "native", *options, incremental=True).play()
        self.assertEqual([(found.status, found.changed, found.incremental) for found in rounds],
                         [(0, [], True), (1, ["work.bc"], True), (0, ["work.bc"], True)])
        self.assertIn("E321", rounds[1].errors)
        self.assertEqual(retained, [initial])
        self.assertEqual(self.seen, [["5"], ["6"]])

        self.compare(*options)
        repaired = recorded_digest(self.out)
        self.assertNotEqual(repaired, initial)
        self.assertEqual(repaired, recorded_digest(self.folder / "fresh"))
        self.assertEqual(repaired, digest_file(bitcode))

    def test_a_program_that_runs_is_replaced_or_named(self):
        self.save("main.crk", 'import "core:host"\nimport "core:io"\nimport lib.{answer}\nfn main(system: host.Host) -> io.Error!void {\n'
                  "    mut block = [8]u8 { repeat 0 }\n    let n = try io.read(system.stdin, mut block)\n    print(answer(41))\n}\n")
        running = []
        def start():
            running.append(subprocess.Popen([self.out / PROGRAM], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True))
            self.addCleanup(running[0].stdout.close)
            self.addCleanup(running[0].kill)
        def end(): self.assertEqual(running[0].communicate("x\n", timeout=60)[0].split(), ["42"])
        source = LIB.replace("+ 1", "+ 2")
        steps = [start, *[None] * 3, self.write("lib.crk", source), *[None] * 5, end, self.write("lib.crk", source), *[None] * 5]
        rounds = Script(self.entry, self.out, steps).play()
        self.assertEqual([found.status for found in rounds], [0, 1, 0] if os.name == "nt" else [0, 0], rounds)
        self.assertEqual(subprocess.run([self.out / PROGRAM], input="x\n", capture_output=True, text=True, timeout=60).stdout.split(), ["43"])

    def test_windows_keeps_a_running_program_until_a_later_save(self):
        real, busy = Path.replace, [True]
        def replace(path, target):
            if path.name == PROGRAM and Path(target).exists() and busy: raise PermissionError(13, "Access is denied")
            return real(path, target)
        source = LIB.replace("+ 1", "+ 2")
        def same_text_later():
            busy.clear()
            self.save("lib.crk", source)
            os.utime(self.folder / "lib.crk", ns=(10**18, 10**18))
        old = []
        def keep(): old.append((self.out / "module.c").read_bytes())
        with mock.patch.object(Path, "replace", replace), mock.patch.object(build_watch, "sys", SimpleNamespace(platform="win32")):
            rounds = self.play(keep, self.write("lib.crk", source), keep, same_text_later)
        self.assertEqual([(found.status, found.changed) for found in rounds], [(0, []), (1, ["lib.crk"]), (0, ["lib.crk"])])
        self.assertIn(f"{PROGRAM} is in use, and Windows does not replace a program that runs", rounds[1].errors)
        self.assertEqual((self.seen, old[0]), ([["42"]] * 3 + [["43"]], old[1]))


class CommandTests(unittest.TestCase):
    def setUp(self):
        held = tempfile.TemporaryDirectory()
        self.addCleanup(held.cleanup)
        self.folder = Path(held.name).resolve()
        self.entry = self.folder / "main.crk"
        self.entry.write_text("fn main() { print(1) }\n")

    def start(self, *options):
        process = subprocess.Popen([sys.executable, ROOT / "crank", "build", "--watch", *options, "-o", self.folder / "out", self.entry], text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        for clean in (process.wait, process.stderr.close, process.stdout.close, process.kill): self.addCleanup(clean)
        return process, self.round(process, 1)

    def round(self, process, number):
        lines = []
        while not lines or not lines[-1].startswith(f"== round {number}: ") or "watching" not in lines[-1]:
            lines.append(process.stdout.readline())
            if not lines[-1]: self.fail(f"it ended: {lines}")
        return lines

    def test_an_edit_and_ctrl_c(self):
        options = ("--watch-compiler", "incremental") if sys.platform == "linux" else ()
        process, lines = self.start(*options)
        self.assertEqual((lines[0], str(self.folder / "out" / PROGRAM) + "\n" in lines), ("== round 1\n", True))
        self.assertRegex(lines[-1], r"^== round 1: ok, watching \d+ paths\n$")
        self.entry.write_text("fn main() { print(missing) }\n")
        self.assertRegex(self.round(process, 2)[-1], "failed")
        self.assertEqual(printed(self.folder / "out"), ["1"])
        if os.name == "nt": return
        process.send_signal(signal.SIGINT)
        output, errors = process.communicate(timeout=60)
        self.assertEqual((process.returncode, output, errors.count("error[")), (130, "", 1))

    @unittest.skipUnless(hasattr(select, "poll"), "the system does not report a closed pipe")
    def test_a_closed_pipe_ends_it_without_an_edit(self):
        process, _ = self.start("--watch-compiler", "fresh")
        process.stdout.close()
        self.assertEqual((process.wait(timeout=60), process.stderr.read()), (0, ""))

    def test_options_that_are_refused(self):
        for options in (("--target", "wasm"), ("--target", "both"), ("--native-artifact", "shared"), ("--emit", "c"), ("--profile", "freestanding"),
                        ("--cache", "on"), ("--reproduce-check",), ("--wasi",), ("--component",), ("--wasm-backend", "direct")):
            errors = io.StringIO()
            with self.subTest(options), redirect_stderr(errors), self.assertRaises(SystemExit) as ended:
                crank.main(["build", "--watch", *options, str(self.entry)])
            self.assertEqual(ended.exception.code, 2)
            self.assertRegex(errors.getvalue(), "error: --watch .*(leave out|without it)")
        with redirect_stderr(errors), self.assertRaises(SystemExit) as ended:
            crank.main(["build", "--watch-compiler", "incremental", str(self.entry)])
        self.assertEqual(ended.exception.code, 2)
        self.assertIn("--watch-compiler requires --watch", errors.getvalue())


if __name__ == "__main__":
    unittest.main()
