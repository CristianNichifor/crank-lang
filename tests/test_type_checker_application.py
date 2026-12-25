"""applications/type_checker: the same problems as its model, and the same report on every backend."""
import os
from pathlib import Path
import random
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
APPLICATION = ROOT / "applications/type_checker"
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(APPLICATION))

from check_wasi import wasi_command  # noqa: E402
import model  # noqa: E402
import programs  # noqa: E402

PROGRAM = "program.exe" if sys.platform == "win32" else "program"
CASES = ROOT / "tests/fixtures/type-checker-cases.txt"
OPTION = "enum Option[T] { None, Some(T) }\ntype P[A, B] { a: A, b: B }\n"
DEEP = 100000


def crank(*arguments):
    return subprocess.run([sys.executable, str(ROOT / "crank"), *map(str, arguments)], cwd=ROOT, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, encoding="utf-8", timeout=600)


def cases():
    """{name: (program, report)}"""
    found = {}
    for part in re.split(r"(?m)^=== (?!report$)", CASES.read_bytes().decode().replace("\r\n", "\n"))[1:]:
        name, rest = part.split("\n", 1)
        text, report = rest.split("=== report\n")
        found[name] = text, report
    return found


def bundle(files):
    return b"".join(b"--- " + name.encode() + b"\n" + text + (b"" if text.endswith(b"\n") else b"\n") for name, text in files.items())


def hostile():
    """{name: (program, the codes of its problems, or None for any)}"""
    def body(text): return OPTION + "fn main() { " + text + " }"
    many = 20000
    return {
        "parentheses": (body("let x = " + "(" * DEEP), ["P002"]),
        "minus signs": (body("let x = " + "-" * DEEP + "1;"), ["P002"]),
        "a sum": (body("let x = 1" + "+1" * DEEP + ";"), ["P002"]),
        "calls in calls": (body("main(" * DEEP), ["P002"]),
        "calls of calls": (body("main" + "()" * DEEP + ";"), ["P002"]),
        "fields of fields": (body("main" + ".a" * DEEP + ";"), ["P002"]),
        "blocks": (body("while true { " * DEEP), ["P002"]),
        "else if": (body("if true {} else " * DEEP + "{}"), ["P002"]),
        "types": (OPTION + "fn f(x: " + "Option[" * DEEP, ["P002"]),
        "patterns": (body("match 1 { " + "Option.Some(" * DEEP), ["P002"]),
        "a type that doubles": (body("let v0 = 1; " + "".join(f"let v{i + 1} = P {{ a: v{i}, b: v{i} }}; " for i in range(200)) + "let x: Int = v35;"), None),
        "types that double and are the same": (body("".join(f"let {v}0 = 1; " + "".join(f"let {v}{i + 1} = P {{ a: {v}{i}, b: {v}{i} }}; " for i in range(30)) for v in "vw")
                                                    + "v30 == w30;"), None),
        "a field that doubles": ("type D[T] { x: D[P[T, T]] }\ntype P[A, B] { a: A, b: B }\nfn f(v0: D[Int]) { " + "".join(f"let v{i + 1} = v{i}.x; " for i in range(300))
                                 + "let x: Int = v300; }", ["E001"]),
        "a match of many steps": ("enum T { V(" + ", ".join(["Bool"] * 24) + ") }\nfn f(t: T) { match t { "
                                  + " ".join("T.V(" + ", ".join("true" if i == j else "_" for j in range(24)) + ") => {}" for i in range(24)) + " } }", ["X001"]),
        "many arms": ("fn f(x: Int) { match x { " + " ".join(f"{i} => {{}}" for i in range(many)) + " } }", ["X003"]),
        "a line of problems": (body("x;" * many), ["N003"] * many),
        "bytes": ("\x00\x01\x7f @ " * many, None),
        "a long name": (body(("y" * DEEP + ";") * 50), ["N003"] * 50),
        "an open text": ('"\\', ["T002"]),
        "nothing": ("", []),
    }


@unittest.skipUnless(shutil.which("clang"), "needs clang")
class TypeCheckerApplicationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        cls.folder = Path(scratch.name)
        cls.build("native", "--target", "native")

    @classmethod
    def build(cls, name, *options):
        built = crank("build", APPLICATION / "main.crk", "--release", *options, "-o", cls.folder / name)
        assert built.returncode == 0, built.stderr

    def report(self, text, *options, command=None, expected=(0, 1)):
        """What the program says of a bundle, with the status that goes with it."""
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "input").write_bytes(text)
            command = command(folder) if command else [str(self.folder / "native" / PROGRAM)]
            run = subprocess.run([*command, "--bundle", *options, "input"], cwd=folder, stdin=subprocess.DEVNULL, capture_output=True, timeout=300)
        # crank run adds a line of its own.
        self.assertEqual(re.sub(rb"^\[[0-9.]+ ms; [0-9]+ interpreter steps\]\r?\n$", b"", run.stderr), b"")
        self.assertIn(run.returncode, expected)
        self.assertEqual(run.returncode, 1 if run.stdout else 0)
        return run.stdout.decode(errors="replace")

    def assert_agrees(self, files, seed, command=None):
        self.assertEqual(sorted(self.report(bundle(files), "--brief", command=command).splitlines()), model.check(files), seed)

    def test_programs_without_a_mistake(self):
        for seed in range(30):
            files = programs.program(random.Random(f"good {seed}"))
            self.assertEqual(self.report(bundle(files)), "", seed)

    def test_one_planted_mistake_is_found_where_it_is(self):
        for seed in range(2):
            for code in programs.PLANTS:
                files, place = programs.program(random.Random(f"{code} {seed}"), code)
                found = self.report(bundle(files), "--brief").splitlines()
                self.assertEqual([line.split(" [")[0] for line in found], [place], (code, seed))
                self.assertEqual(found, model.check(files), (code, seed))

    def test_damaged_programs_have_the_problems_of_the_model(self):
        for seed in range(60):
            chosen = random.Random(f"damaged {seed}")
            self.assert_agrees(programs.damaged(programs.program(chosen), chosen), seed)

    def test_the_reports_of_the_cases(self):
        for name, (text, wanted) in cases().items():
            with self.subTest(name):
                self.assertEqual(self.report(text.encode()), wanted)
                if name != "limits": self.assert_agrees(model.split(text.encode()), name)

    def test_hostile_texts_end_in_a_report(self):
        for name, (text, wanted) in hostile().items():
            with self.subTest(name):
                found = self.report(text.encode("latin-1"), "--brief").splitlines()
                if wanted is not None: self.assertEqual([line.split(": ")[1][:4] for line in found], wanted)

    def test_a_hundred_thousand_lines(self):
        text = programs.large(100000)
        self.assertEqual(self.report(text), "")
        # The last function returns a value of the wrong type.
        self.assertEqual(self.report(text + b"fn last() -> Int { return true; }\n", "--brief").split(": ")[1][:4], "E001")

    def test_modules_are_files_beside_the_first_one(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "deep").mkdir()
            (Path(folder) / "deep/main.tiny").write_bytes(b"import other\nimport none\nfn main() { other.f(1); }\n")
            (Path(folder) / "deep/other.tiny").write_bytes(b"fn f() {}\r\nfn g() -> Int {}\r\n")

            def run(*words):
                done = subprocess.run([str(self.folder / "native" / PROGRAM), *words], cwd=folder, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
                return done.returncode, done.stdout, done.stderr

            wanted = ["deep/main.tiny:2:8: M001", "deep/main.tiny:3:13: E002 [deep/other.tiny:1:4]", "deep/other.tiny:2:16: E009 [deep/other.tiny:2:11]"]
            self.assertEqual(run("--brief", "deep/main.tiny"), (1, "\n".join(wanted) + "\n", ""))
            self.assertEqual(run("deep/none.tiny"), (2, "", "type_checker: no such file or directory\n"))
            usage = (2, "", "type_checker: usage: type_checker [--brief] [--bundle] FILE.tiny\n")
            for words in ([], ["--other", "a.tiny"], ["deep/main.txt"], ["a.tiny", "b.tiny"]): self.assertEqual(run(*words), usage)

    @unittest.skipUnless(sys.platform == "linux", "needs the sanitizers of Linux")
    def test_sanitizers_find_nothing_and_no_memory_is_left(self):
        program = self.folder / "sanitized"
        done = subprocess.run(["clang", "-std=c11", "-O1", "-g", "-w", "-fsanitize=address,undefined", "-fno-sanitize-recover=all", self.folder / "native/module.c",
                               "-lm", "-lpthread", "-o", program], capture_output=True, text=True, timeout=600)
        self.assertEqual(done.returncode, 0, done.stderr)
        traced = re.search(r"^TracerPid:\s*(\d+)", Path("/proc/self/status").read_text(), re.M)
        leaks = 0 if traced and int(traced[1]) else 1
        command = lambda folder: ["env", f"ASAN_OPTIONS=detect_leaks={leaks}", str(program)]
        for name, (text, wanted) in cases().items(): self.assertEqual(self.report(text.encode(), command=command), wanted, name)
        for seed in range(15):
            chosen = random.Random(f"sanitized {seed}")
            self.assert_agrees(programs.damaged(programs.program(chosen), chosen), seed, command)
        for name, (text, _) in hostile().items(): self.report(text.encode("latin-1"), "--brief", command=command)

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("node"), "needs a WASI host with folders")
    def test_the_reports_are_the_same_on_the_other_backends(self):
        for backend in ("direct", "clang"): self.build(backend, "--target", "wasm", "--wasm-backend", backend, "--wasi")
        commands = {backend: lambda folder, backend=backend: wasi_command(self.folder / backend / "module.wasm", folder=folder) for backend in ("direct", "clang")}
        commands["interpreter"] = lambda folder: [sys.executable, str(ROOT / "crank"), "run", "--backend", "interpreter", "--steps", "1000000000", str(APPLICATION / "main.crk"), "--"]
        everything = cases()
        # The interpreter is slow, so it takes some, and "limits" is too deep for it in an ordinary run.
        some = ["modules", "values of the wrong type", "matches that leave something out", "types that stay open"]
        for backend, command in commands.items():
            for name in some if backend == "interpreter" else everything:
                with self.subTest(backend=backend, name=name):
                    text, wanted = everything[name]
                    self.assertEqual(self.report(text.encode(), command=command), wanted)


@unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "needs clang and node")
class TypeCheckerUnitTests(unittest.TestCase):
    def test_unit_tests_pass_on_every_backend(self):
        run = crank("test", "--backend", "all", "--steps", 5000000, APPLICATION / "checks.crk")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(run.stdout.count("11/11 tests passed"), 4)


if __name__ == "__main__":
    unittest.main()
