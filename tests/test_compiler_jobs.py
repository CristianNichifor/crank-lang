"""crank build --compiler-jobs N writes the files, prints the messages and ends with the status of a serial build."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from fresh_process import FreshProcessCase

ROOT = Path(__file__).resolve().parents[1]
FORKS = sys.platform == "linux" and hasattr(os, "fork") and len(os.sched_getaffinity(0)) > 1
# Runs crank.py as the command does and reports which engine forked, what was imported and which children are left.
DRIVER = '''
import json, os, runpy, signal, sys
root, report, sabotage = sys.argv[1:4]
sys.argv = ["crank", *sys.argv[4:]]
sys.path.insert(0, root)
main, forks = os.getpid(), []
if sabotage == "no fork":
    if hasattr(os, "fork"): del os.fork
elif sabotage:
    from crank_lang.support import parallel_budget
    parallel_budget.STALL_SECONDS = 0.3
fork = getattr(os, "fork", None)
def watched():
    pid = fork()
    if pid:
        forks.append(sys._getframe(1).f_globals["__name__"].rpartition(".")[2])
        if sabotage: os.kill(pid, getattr(signal, sabotage))
    return pid
if fork: os.fork = watched
try: runpy.run_path(root + "/crank.py", run_name="__main__")
finally:
    if os.getpid() == main:
        try: left = bool(fork) and os.waitpid(-1, os.WNOHANG) and True
        except ChildProcessError: left = False
        parallel = [name for name in sys.modules if name.rpartition(".")[2].startswith("parallel_")]
        with open(report, "w") as out: json.dump({"forks": forks, "left": left, "parallel": sorted(parallel)}, out)
'''


class Case(FreshProcessCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()

    def crank(self, *arguments, sabotage="", check=True):
        report = self.root / "report.json"
        report.unlink(missing_ok=True)
        run = subprocess.run([sys.executable, "-c", DRIVER, str(ROOT), str(report), sabotage, *map(str, arguments)],
                             capture_output=True, text=True, timeout=300)
        if check: self.assertEqual(run.returncode, 0, run.stderr)
        found = json.loads(report.read_text())
        self.assertFalse(found["left"], "a worker outlived the command")
        return (run.returncode, run.stdout, run.stderr), found

    def build(self, source, *options, **how):
        """(what the command said, every file it wrote, the report), always built in the same folder."""
        output = self.root / "out"
        shutil.rmtree(output, ignore_errors=True)
        said, found = self.crank("build", source, "-o", output, *options, **how)
        files = {str(path.relative_to(output)): path.read_bytes() for path in sorted(output.rglob("*")) if path.is_file()}
        return said, files, found

    def assert_same(self, expected, actual):
        self.assertEqual(actual[0], expected[0])
        self.assertEqual(list(actual[1]), list(expected[1]))
        self.assertEqual([name for name in expected[1] if actual[1][name] != expected[1][name]], [])

    def project(self, modules=8, functions=120):
        """Large enough for the parser (in bytes, mostly comments) and the emitter (in nodes) to start workers."""
        note = "one of many functions " * 8
        for at in range(modules):
            lines = [f"export fn f{at}_0(x: i32) -> i32 {{ return x ^ {at} }}"]
            lines += [f"export fn f{at}_{n}(x: i32) -> i32 {{ return (f{at}_{n - 1}(x) & 65535) + {n} }} // {note}"
                      for n in range(1, functions)]
            self.write(f"m{at}.crk", "\n".join(lines) + "\n")
        calls = " + ".join(f"(f{at}_{functions - 1}({at}) & 1023)" for at in range(modules))
        return self.write("main.crk", "".join(f"import m{at}.{{f{at}_{functions - 1}}}\n" for at in range(modules))
                          + f"fn main() {{ print({calls}) }}\n")

    def write(self, name, source):
        path = self.root / name
        path.write_text(source)
        return path


class OptionTests(Case):
    def test_invalid_values_are_refused(self):
        source = self.write("main.crk", "fn main() {}\n")
        for value in ("0", "00", "-1", "2.0", "two", "", " 2", "1_0", "²"):
            with self.subTest(value=value):
                (status, _, errors), _ = self.crank("build", source, f"--compiler-jobs={value}", check=False)
                self.assertEqual(status, 2)
                self.assertIn(f"--compiler-jobs: expected a whole number of at least 1, not {value!r}", errors)

    def test_it_is_hidden_and_belongs_to_build(self):
        (_, text, _), _ = self.crank("build", "--help")
        self.assertIn("--component", text)
        self.assertNotIn("compiler-jobs", text)
        self.assertNotRegex(text, r"--comp?[ ,\]]")
        source = self.write("main.crk", "fn main() {}\n")
        for command in ("check", "run", "test"):
            with self.subTest(command=command):
                (status, _, errors), _ = self.crank(command, source, "--compiler-jobs", "2", check=False)
                self.assertEqual(status, 2)
                self.assertIn("--compiler-jobs", errors)

    def test_the_short_forms_of_component_still_work(self):
        source = self.write("main.crk", "fn main() {}\n")
        for option in ("--com", "--comp", "--compo", "--component"):
            with self.subTest(option=option):
                (_, _, errors), _ = self.crank("build", source, option, check=False)
                self.assertIn("--component requires --target wasm", errors)

    def test_a_platform_without_fork_builds_alone(self):
        source = self.project()
        plain = self.build(source, "--emit", "c")
        alone = self.build(source, "--emit", "c", "--compiler-jobs", "4", sabotage="no fork")
        self.assert_same(plain, alone)
        self.assertEqual(alone[2]["forks"], [])

    def test_one_job_imports_and_forks_nothing(self):
        source = self.project()
        plain, one = (self.build(source, "--emit", "c", *options) for options in ((), ("--compiler-jobs", "1")))
        self.assert_same(plain, one)
        for _, _, found in (plain, one): self.assertEqual((found["forks"], found["parallel"]), ([], []))


@unittest.skipUnless(FORKS, "Workers need fork on Linux and a second CPU")
class SameBuildTests(Case):
    def test_a_project_of_many_modules(self):
        source = self.project()
        for options in (("--emit", "c"), ("--target", "native")):
            serial = self.build(source, *options)
            for jobs in (2, 4, 4):  # the second 4 repeats the first
                with self.subTest(options=options, jobs=jobs):
                    found = self.build(source, *options, "--compiler-jobs", jobs)
                    self.assert_same(serial, found)
                    cpus = min(jobs, len(os.sched_getaffinity(0)))
                    # A debug build has line numbers, which only the ordinary emitter writes.
                    emitters = 0 if "native" in options else cpus - 1
                    self.assertEqual(found[2]["forks"], ["parallel_parse"] * (cpus - 1) + ["parallel_emit"] * emitters)

    def test_a_project_without_work_starts_nothing(self):
        source = self.write("main.crk", "fn main() {}\n")
        for options in (("--emit", "c"), ("--target", "native", "--release")):
            serial = self.build(source, *options)
            for jobs in (2, 4):
                with self.subTest(options=options, jobs=jobs):
                    found = self.build(source, *options, "--compiler-jobs", jobs)
                    self.assert_same(serial, found)
                    self.assertEqual(found[2]["forks"], [])

    def test_killed_and_stopped_workers_are_recovered(self):
        source = self.project()
        serial = self.build(source, "--emit", "c")
        for sabotage in ("SIGKILL", "SIGSTOP"):
            with self.subTest(sabotage=sabotage):
                found = self.build(source, "--emit", "c", "--compiler-jobs", "4", sabotage=sabotage)
                self.assert_same(serial, found)
                self.assertEqual(set(found[2]["forks"]), {"parallel_parse", "parallel_emit"})

    def test_messages_for_invalid_input_are_the_serial_ones(self):
        source = self.project()
        first, last, big = self.root / "m1.crk", self.root / "m6.crk", "9" * 5000
        good = first.read_text(), last.read_text()
        cases = {"syntax": ("export fn ( {}\n", ""), "syntax twice": ("export fn ( {}\n", "export fn ) {}\n"),
                 "types twice": ("export fn bad() -> i32 { return true }\n", "export fn bad() -> bool { return 1 }\n"),
                 "literal after syntax": ("export fn ( {}\n", f"export fn big() -> i64 {{ return {big} }}\n"),
                 "literal alone": ("", f"export fn big() -> i64 {{ return {big} }}\n")}
        for name, added in cases.items():
            for path, text, more in zip((first, last), good, added): path.write_text(text + more)
            serial = self.build(source, "--emit", "c", check=False)
            self.assertEqual(serial[0][0], 1)
            for jobs in (2, 4):
                with self.subTest(name=name, jobs=jobs):
                    found = self.build(source, "--emit", "c", "--compiler-jobs", jobs, check=False)
                    self.assert_same(serial, found)
                    self.assertIn("parallel_parse", found[2]["forks"])

    def test_checked_and_direct_wasm_builds(self):
        source = self.project()
        for options in (("--emit", "c", "--verify-ir"), ("--target", "wasm", "--wasm-backend", "direct", "--reuse-direct", "--release")):
            with self.subTest(options=options):
                serial, found = (self.build(source, *options, "--compiler-jobs", jobs) for jobs in (1, 4))
                self.assert_same(serial, found)
                self.assertEqual(set(found[2]["forks"]), {"parallel_parse"})  # the emitter refuses audits

    def test_the_repeat_of_a_reproduce_check_is_serial(self):
        source = self.project()
        said, _, found = self.build(source, "--emit", "c", "--reproduce-check", "--compiler-jobs", "2")
        self.assertEqual(said[0], 0)
        self.assertEqual(found["forks"], ["parallel_parse", "parallel_emit"])


@unittest.skipUnless(FORKS, "Workers need fork on Linux and a second CPU")
class ApplicationTests(Case):
    def same(self, *options):
        from crank_lang.incremental.parallel_parse import MIN_BYTES, scout
        from crank_lang.support.parallel_budget import budget

        source = ROOT / "applications/kv/main.crk"
        # KV's imports put it close enough to the parser threshold for a core edit to cross it.
        modules = scout(source, target="native")
        parse = sum(len(text) for _, text in modules) >= MIN_BYTES
        serial = self.build(source, *options)
        for jobs in (2, 4):
            with self.subTest(jobs=jobs):
                found = self.build(source, *options, "--compiler-jobs", jobs)
                self.assert_same(serial, found)
                workers = budget(jobs) - 1
                parsers = min(workers, len(modules) - 1) if parse else 0
                self.assertEqual(found[2]["forks"], ["parallel_parse"] * parsers + ["parallel_emit"] * workers)

    def test_kv_as_c(self): self.same("--emit", "c")

    def test_kv_as_a_native_release(self): self.same("--release", "--target", "native")


if __name__ == "__main__": unittest.main()
