"""Native debug builds name the trap code and source line; release text is unchanged."""
from pathlib import Path
import re
import shutil
import signal
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend import build
from conformance import checked, command
from frontend import Fault
from runtime import CALL_DEPTH, Interpreter

REPORT = re.compile(r"^(.*:\d+:\d+): error\[(R\d+)\]: (.*)$", re.M)

RECURSION = """fn down(n: i32) -> i32 {
    if n == 0 { return 0 }
    return down(n - 1) + 1
}

fn main() {
    print("start")
    print(down(DEPTH))
}
"""


class InterpreterDepthTests(unittest.TestCase):
    def run_depth(self, depth):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "main.crk"
            source.write_text(RECURSION.replace("DEPTH", str(depth)))
            lines = []
            interpreter = Interpreter(checked(source), lines.append)
            frames = sys.getrecursionlimit()
            try: interpreter.run()
            finally: self.assertEqual((sys.getrecursionlimit(), interpreter.depth), (frames, 0))
            return lines

    def test_limit_is_a_thousand_calls(self):
        # main and down(0) are calls too.
        self.assertEqual(self.run_depth(CALL_DEPTH - 2), ["start", str(CALL_DEPTH - 2)])
        with self.assertRaises(Fault) as raised:
            self.run_depth(CALL_DEPTH - 1)
        self.assertEqual(raised.exception.diagnostic.code, "R011")


@unittest.skipUnless(shutil.which("clang"), "Clang required for native builds")
class TrapReportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def program(self, text, **options):
        source = self.directory / "main.crk"
        source.write_text(text)
        return self.build(source, **options)

    def build(self, source, **options):
        output = self.directory / Path(source).stem / ("release" if options.get("optimize") else "debug")
        build(checked(source), output, target="native", native_artifact="exe", **options)
        return output

    def interpreted(self, source):
        with self.assertRaises(Fault) as raised:
            Interpreter(checked(source), lambda _: None).run()
        token = raised.exception.diagnostic.token
        return f"{token.file}:{token.line}:{token.col}", raised.exception.diagnostic.code

    def test_every_trap_fixture_reports_the_interpreter_site(self):
        for source in sorted((ROOT / "tests" / "trap").glob("*.crk")):
            with self.subTest(source=source.name):
                run = command([self.build(source) / "program"])
                self.assertLess(run.returncode, 0)
                reports = REPORT.findall(run.stderr.decode())
                self.assertEqual([report[:2] for report in reports], [self.interpreted(source)], run.stderr)

    def test_output_before_the_trap_comes_out(self):
        output = self.program("fn main() {\n    let values = [3]i32 { 1, 2, 3 }\n    print(\"before\")\n"
                              "    mut index = 0\n    while index < 8 {\n"
                              "        print(values[index])\n        index = index + 1\n    }\n}\n")
        run = command([output / "program"])
        self.assertEqual(run.stdout, b"before\n1\n2\n3\n")
        self.assertEqual(run.stderr.decode(),
                         f"{self.directory / 'main.crk'}:6:21: error[R004]: Index 3 is outside 0..2\n")

    def test_assertion_and_division_codes(self):
        cases = {"R010": "    let one = 1\n    assert(one == 2)", "R005": "    let zero = 0\n    print(4 / zero)"}
        for code, body in cases.items():
            with self.subTest(code=code):
                run = command([self.program("fn main() {\n" + body + "\n}\n") / "program"])
                self.assertIn("main.crk:3:", run.stderr.decode())
                self.assertIn(f"error[{code}]", run.stderr.decode())

    @unittest.skipUnless(sys.platform == "linux", "The stack watch is Linux only")
    def test_stack_overflow_is_r011(self):
        output = self.program(RECURSION.replace("DEPTH", "100000000"))
        run = command([output / "program"])
        self.assertEqual((run.stdout, run.stderr), (b"start\n", b"error[R011]: Stack overflow\n"))
        # The trap instruction raises SIGILL on x86-64 and SIGTRAP on AArch64.
        self.assertIn(-run.returncode, (signal.SIGILL, signal.SIGTRAP))

    @unittest.skipUnless(sys.platform == "linux", "The stack watch is Linux only")
    def test_other_faults_keep_their_signal(self):
        output = self.program("import \"base:ptr\"\nfn main() {\n    unsafe {\n"
                              "        let p = ptr.from_address(i32, 4096)\n        print(ptr.read(p))\n    }\n}\n")
        run = command([output / "program"])
        self.assertEqual((run.returncode, run.stderr), (-signal.SIGSEGV, b""))

    def test_release_text_has_no_report(self):
        output = self.build(ROOT / "tests" / "trap" / "bounds.crk", optimize=True)
        text = "".join(path.read_text() for path in output.rglob("*.[ch]"))
        self.assertNotIn("uni_trap_at", text)
        self.assertNotIn("bounds.crk", text)
        run = command([output / "program"])
        self.assertLess(run.returncode, 0)
        self.assertEqual(run.stderr, b"")


if __name__ == "__main__":
    unittest.main()