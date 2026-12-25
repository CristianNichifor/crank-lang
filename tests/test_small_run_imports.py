"""crank run loads layout and cleanup-plan code only for a program that needs it."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.frontend.frontend import Ty
from crank_lang.interpreter.runtime import Interpreter, Result
from tools.checks.conformance import checked

ROOT = Path(__file__).resolve().parent.parent
LAYOUTS = "crank_lang.backends.shared.backend_layouts"
CLEANUP = "crank_lang.backends.shared.backend_cleanup"

HELLO = 'fn main() {\n    print("hello")\n}\n'
CLEANUP_PROGRAM = '''import "base:cleanup"

type Noisy { id: i32 }

impl cleanup.Cleanup for Noisy {
    fn cleanup(self: mut Self) {
        print(self.id)
    }
}

fn main() {
    let a = Noisy { id: 1 }
    let b = Noisy { id: 2 }
    print(a.id + b.id)
}
'''


def run_cli(source):
    """Standard output, status and the modules one crank run process imported."""
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "program.crk"
        path.write_text(source)
        proc = subprocess.run([sys.executable, "-X", "importtime", str(ROOT / "crank"), "run", str(path)],
                              capture_output=True, text=True, cwd=ROOT, timeout=300,
                              stdin=subprocess.DEVNULL)
    modules = {line.rsplit("|", 1)[1].strip() for line in proc.stderr.splitlines() if line.startswith("import time:")}
    return proc.stdout, proc.returncode, modules


class SmallRunImports(unittest.TestCase):
    def test_small_program_loads_no_layout_or_cleanup_code(self):
        output, status, modules = run_cli(HELLO)
        self.assertEqual((output, status), ("hello\n", 0))
        self.assertIn("crank_lang.interpreter.runtime", modules)
        self.assertNotIn(LAYOUTS, modules)
        self.assertNotIn(CLEANUP, modules)

    def test_cleanup_program_loads_plans_and_runs_cleanup_in_order(self):
        output, status, modules = run_cli(CLEANUP_PROGRAM)
        self.assertEqual((output, status), ("3\n2\n1\n", 0))
        self.assertIn(CLEANUP, modules)
        self.assertNotIn(LAYOUTS, modules)

    def test_growing_buffer_loads_layouts(self):
        output, status, modules = run_cli((ROOT / "examples" / "word-count.crk").read_text())
        self.assertEqual(status, 0)
        self.assertIn(LAYOUTS, modules)


class LazyLayouts(unittest.TestCase):
    SOURCE = """type Pair { left: i64, right: i32 }

fn probe() -> i32 {
    let p = Pair { left: 1, right: 2 }
    return p.right
}

fn main() {
    print(probe())
}
"""

    def program(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "program.crk"
        path.write_text(self.SOURCE)
        return checked(path)

    def test_layouts_are_built_once_from_the_program_records(self):
        vm = Interpreter(self.program())
        self.assertNotIn("layouts", vm.__dict__)
        self.assertEqual(vm.run("probe"), 2)
        self.assertNotIn("layouts", vm.__dict__)  # running a scalar program asks for no layout
        layouts = vm.layouts
        self.assertIs(vm.layouts, layouts)
        self.assertIs(layouts.records, vm.checker.records)
        self.assertEqual(layouts.layout(Ty("Pair"), "native64").size, 16)

    def test_each_interpreter_has_its_own_layouts_and_accepts_a_replacement(self):
        first, second = Interpreter(self.program()), Interpreter(self.program())
        self.assertIsNot(first.layouts, second.layouts)
        first.layouts = second.layouts
        self.assertIs(first.layouts, second.layouts)

    def test_program_without_cleanup_has_no_plans(self):
        self.assertIsNone(Interpreter(self.program()).drop_plans)


if __name__ == "__main__":
    unittest.main()
