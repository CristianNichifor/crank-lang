"""A module says the same as an import and as the entry: calls through its locals, and the names in its diagnostics."""
from pathlib import Path
import tempfile
import unittest

from crank_lang.frontend.frontend import Binding, Checker, Fault, Node, Token, Ty, function_type
from crank_lang.frontend.modules import compile_path
from crank_lang.incremental.module_faults import FaultStore
from crank_lang.incremental.module_store import WholeProgram
from crank_lang.interpreter.runtime import Interpreter
from crank_lang.ir.ir import lower

ROOT = Path(__file__).resolve().parents[1]

CALLS = '''import "core:mem"
type Shape { side: i32 }
fn twice(x: i32) -> i32 { return x * 2 }
fn apply(act: ref fn(i32) -> i32, x: i32) -> i32 { return act(x) }
fn through(act: fn(i32) -> i32) -> i32 { return act(5) }
fn owned(act: own fn(i32) -> i32) -> i32 { return act(6) }
fn closed() -> mem.ArenaError!i32 {
    mut heap = system_allocator()
    mut space = try arena(mut heap, 256)
    let base = 100
    let act = try closure_in(space, fn [copy base](x: i32) -> i32 { return x + base })
    return act(1) + owned(move act)
}
fn locals() -> i32 {
    let act = twice
    mut sum = act(4)
    for i in 0 as i32..3 {
        let step = twice
        sum = sum + step(i)
    }
    if sum > 3 { sum = sum + apply(fn [copy sum](x: i32) -> i32 { return x + sum }, 5) }
    return sum
}
pub fn total() {
    print(locals(), apply(twice, 3), through(twice))
    print(closed() catch 0)
}
'''
# Functions of the entry with the names of those locals; none of them may be called.
OTHERS = '''fn act(x: i32) -> i32 { return x - 1000 }
fn step(x: ref fn(i32) -> i32) -> i32 { return x(1) }
'''
SPAWN = '''import "base:mem"
error Error { include task.Error, include mem.Error }
fn work(x: i64) -> i64 { return x + 1 }
fn run(executor: task.Executor, act: fn(i64) -> i64) -> Error!void {
    try task_scope s = task.scope(executor, task.Policy.join_all) {
        let a = try spawn s, act(1)
        let done = try task.join(move a)
        print(done)
    }
}
pub fn total(executor: task.Executor) { run(executor, work) catch |e| print(error_message(e)) }
'''


class CallScopeTests(unittest.TestCase):
    def test_checking_a_call_probes_each_scope_at_most_once(self):
        token = Token("id", "system_allocator", 0, 16, 1, 1)
        checker = Checker(Node("program", token))
        checker.trait_dispatch = {}
        probes = []

        class Scope(dict):
            def get(self, name, default=None):
                probes.append(name)
                return super().get(name, default)

            def __contains__(self, name):
                probes.append(name)
                return super().__contains__(name)

        outer, inner = Scope(), Scope()
        checker.scopes = [outer, inner]

        def call(**attrs):
            probes.clear()
            head = Node("name", token, token.text, attrs=attrs)
            return checker.call(Node("call", token, children=[head]))

        self.assertEqual(call(), Ty("SystemAllocator"))
        self.assertEqual(probes, [token.text, token.text])
        outer[token.text] = Binding(function_type((), Ty("i32")), False)
        inner[token.text] = Binding(function_type((), Ty("bool")), False)
        self.assertEqual(call(), Ty("bool"))
        self.assertEqual(probes, [token.text])
        self.assertEqual(call(names_top_level=True), Ty("SystemAllocator"))
        self.assertEqual(probes, [])
        inner.clear()
        self.assertEqual(call(), Ty("i32"))
        self.assertEqual(probes, [token.text, token.text])


class ImportedLocalCalls(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.folder = Path(holder.name).resolve()

    def write(self, lib, main):
        (self.folder / "lib.crk").write_text(lib)
        path = self.folder / "main.crk"
        path.write_text(main)
        return path

    def found(self, path):
        """What the ordinary check says first, which a module store must repeat or leave to it."""
        try:
            _, checker, diagnostics, _ = compile_path(path)
            if not diagnostics: lower(checker)
        except Fault as fault: diagnostics = fault.diagnostics
        said = [(d.code, d.message, d.hint, d.token.line) for d in diagnostics]
        try: stored = [(d.code, d.message, d.hint, d.token.line) for d in FaultStore(path).check().diagnostics]
        except WholeProgram: stored = said
        self.assertEqual(stored, said)
        return said[0] if said else None

    def printed(self, path):
        out = []
        self.assertIsNone(self.found(path))
        Interpreter(lower(compile_path(path)[1]), out.append).run()
        return out

    def refused(self, body, others="", lib=""):
        return self.found(self.write(f"{lib}pub fn total() -> i32 {{\n{body}\n}}\n", f"import lib.{{total}}\n{others}fn main() {{ print(total()) }}\n"))

    def test_a_local_function_value_is_called_as_in_the_entry(self):
        alone = self.folder / "alone.crk"
        alone.write_text(CALLS + "fn main() { total() }\n")
        want = self.printed(alone)
        self.assertEqual(want[0].split(), ["33", "6", "10"])
        for others in ("", OTHERS):
            with self.subTest(others=others):
                self.assertEqual(self.printed(self.write(CALLS, f"import lib.{{total}}\n{others}fn main() {{ total() }}\n")), want)

    def test_a_name_that_is_no_local_there_stays_unknown(self):
        unknown = ("E101", "Unknown function act in this module", "", 2)
        for others in ("", OTHERS):
            for body in ("    if true { let act = 1 } return act(1)", "    let act = act(1) return 1",
                         "    for act in 0..3 { } return act(1)", "    return act(1) let act = 1"):
                with self.subTest(body, others=others): self.assertEqual(self.refused(body, others), unknown)
        self.assertEqual(self.refused("    return duble(1)", lib="fn double(x: i32) -> i32 { return x }\n"),
                         ("E101", "Unknown function duble in this module", "Did you mean double?", 3))

    def test_a_local_that_is_no_function_does_not_reach_one_of_the_entry(self):
        for others in ("", OTHERS):
            with self.subTest(others=others):
                self.assertEqual(self.refused("    let act = 1\n    return act(1)", others)[:2], ("E101", "Unknown function act"))

    def test_the_value_of_a_function_of_the_entry_is_not_seen(self):
        for others in ("", OTHERS):
            with self.subTest(others=others):
                self.assertEqual(self.refused("    let step = act\n    return step(1)", others),
                                 ("E101", "Unknown name 'act'", "Declare the name before using it.", 2))
                self.assertEqual(self.refused("    return through(act)", others, "fn through(call: fn(i32) -> i32) -> i32 { return call(1) }\n")[:2],
                                 ("E101", "Unknown name 'act'"))

    def test_a_local_does_not_shadow_a_function_of_its_module(self):
        self.assertEqual(self.refused("    let act = 1\n    return act", lib="fn act(x: i32) -> i32 { return x }\n")[:2],
                         ("E205", "Local name act shadows a module symbol"))

    def test_spawn_of_a_local_does_not_run_a_function_of_the_entry(self):
        for others in ("", "fn act(x: i64) -> i64 { return x - 100 }\n"):
            with self.subTest(others=others):
                path = self.write(SPAWN, f"import lib.{{total}}\n{others}fn main(host: Host) {{ total(task.parallel(host)) }}\n")
                self.assertEqual(self.found(path)[:2], ("E301", "spawn takes a direct call to a named function"))

    def test_a_diagnostic_of_an_import_names_what_the_source_names(self):
        # E160, E108 by a value, E230, E108, E302 and E112 by a spawn, E384.
        for name, shown in (("closure-escaping-copy", "f"), ("function-value-arity", "f expects"), ("closure-escaping-after-reset", "Closure f"),
                            ("spawn-argument-count", "twice expects"), ("task-spawn-using", "report declares"),
                            ("scalar-argument-spawn", "in call to bump"), ("wrapping-bare-name", "int.wrapping_mul")):
            with self.subTest(name):
                source = ROOT / "tests" / "reject" / f"{name}.crk"
                lib = source.read_text()
                self.assertEqual(lib.count("fn main("), 1)
                lib = lib.replace("fn main(", "pub fn start(")
                path = self.write(lib, "import lib.{start}\nfn main() { }\n")
                code, message, hint, line = self.found(path)
                self.assertIn(shown, message)
                self.assertEqual((code, message, hint, line), self.found(source))


if __name__ == "__main__":
    unittest.main()
