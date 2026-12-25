"""Task loan walkers: each node once, the same spawns in the same order, the same first error."""
import contextlib
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from crank_lang.frontend.frontend import Fault, Node, Token, expression_children
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.ir.ir import lower
from crank_lang.semantics import task_loans
from crank_lang.semantics.task_loans import every, refuse_extern, spawned_calls

TOKEN = Token("name", "x", 0, 1, 1, 1, "a297.crk")

HEAD = '''error Error { include task.Error }
enum Mode { Low, High, Off }

fn double(n: i64) -> i64 { return 2 * n }
fn triple(n: i64) -> i64 { return 3 * n }
fn apply(f: fn(i64) -> i64, n: i64) -> i64 { return f(n) }
fn twice(f: fn(i64) -> i64, n: i64) -> i64 { return apply(f, apply(f, n)) }
'''

# Spawns two levels inside match arms, and two tasks that reach indirect calls.
NESTED = HEAD + '''
fn run(mode: Mode, inner: Mode) -> Error!i64 {
    mut sum: i64 = 0
    match mode {
        Mode.Low {
            match inner {
                Mode.Low {
                    try task_scope tasks = task.scope(task.sequential(), task.Policy.join_all) {
                        let a = try spawn tasks, apply(double, 2)
                        let b = try spawn tasks, twice(triple, 3)
                        sum = try task.join(move a) + try task.join(move b)
                    }
                }
                Mode.High { sum = 1 }
                Mode.Off { sum = 2 }
            }
        }
        Mode.High { sum = 3 }
        Mode.Off { sum = 4 }
    }
    return sum
}
fn main() {
    let got = run(Mode.Low, Mode.Low) catch 0
    print(got)
}
'''

# Two tasks are given a C pointer: the one in the arm comes first in the source.
POINTERS = '''import "base:c"

error Error { include task.Error }
enum Mode { Low, High }

fn len(p: Ptr(u8)) -> usize { return 1 }
fn size(p: Ptr(u8)) -> usize { return 2 }
fn go(p: Ptr(u8), mode: Mode) -> Error!void {
    match mode {
        Mode.Low {
            try task_scope tasks = task.scope(task.sequential(), task.Policy.join_all) {
                let first = try spawn tasks, len(p)
            }
        }
        Mode.High { print(0) }
    }
    try task_scope tasks = task.scope(task.sequential(), task.Policy.join_all) {
        let second = try spawn tasks, size(p)
    }
}
fn main() { print(1) }
'''

# Two tasks reach a C function, the second one through a function value.
EXTERN = '''error Error { include task.Error }
enum Mode { Low, High }

extern "C" fn abs(x: i32) -> i32;

fn mag(x: i64) -> i64 { unsafe { return abs(x as i32) as i64 } }
fn call_value(f: fn(i64) -> i64, x: i64) -> i64 { return f(x) }
fn deep(x: i64) -> i64 { return mag(x) }
fn work(mode: Mode) -> Error!void {
    match mode {
        Mode.Low {
            try task_scope tasks = task.scope(task.sequential(), task.Policy.join_all) {
                let first = try spawn tasks, call_value(mag, 2)
                let second = try spawn tasks, deep(2)
            }
        }
        Mode.High { print(0) }
    }
}
fn main() { work(Mode.Low) catch |e| print(error_message(e)) }
'''


def reference_every(roots):
    """every() as it was: an arm gives its statements twice."""
    pending = list(reversed(roots))
    while pending:
        node = pending.pop()
        yield node
        pending.extend(reversed(list(expression_children(node))))
        for key in ("body", "else", "arms"): pending.extend(reversed(node.attrs.get(key) or ()))
        if node.kind == "arm": pending.extend(reversed(node.children))


def reference_spawned_calls(roots):
    return (node for node in reference_every(roots) if "task_spawn" in node.attrs)


def first_visits(nodes):
    seen, order = set(), []
    for node in nodes:
        if id(node) not in seen:
            seen.add(id(node))
            order.append(node)
    return order


def same(test, got, want):
    test.assertEqual([id(node) for node in got], [id(node) for node in want])


def load(source):
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "main.crk"
        path.write_text(source)
        program, checker, diagnostics, sources = ModuleLoader().load(str(path))
    return checker, diagnostics


def told(source, **patched):
    """The first diagnostic of checking and lowering source."""
    with mock.patch.multiple(task_loans, **patched) if patched else contextlib.nullcontext():
        try:
            checker, diagnostics = load(source)
            if diagnostics: found = diagnostics[0]
            else:
                lower(checker)
                return None
        except Fault as fault:
            found = fault.diagnostic
    return (found.code, found.message, found.hint, found.token.line, found.token.col,
            tuple((text, token.line, token.col) for text, token in found.notes))


def name(value):
    return Node("name", TOKEN, value)


class WalkerShapeTest(unittest.TestCase):
    def tree(self):
        spawn = Node("call", TOKEN, None, [name("worker"), name("a")], {"task_spawn": ("h", 1)})
        dropped = name("dropped")
        # native_allocator: the first operand is a type, which no walk reads.
        allocator = Node("call", TOKEN, None, [name("native_allocator"), dropped, name("kept")])
        record = Node("record", TOKEN, "Pair", [name("base")], {"fields": {"left": name("l"), "right": spawn}})
        empty = Node("record", TOKEN, "Unit", [name("only")], {"fields": {}})
        inner = Node("match", TOKEN, None, [name("inner")], {"arms": [
            Node("arm", TOKEN, "A", [Node("expr", TOKEN, None, [record])]),
            Node("arm", TOKEN, "B", [Node("expr", TOKEN, None, [allocator])], {"body": [name("guarded")]})]})
        outer = Node("match", TOKEN, None, [name("outer")], {"arms": [
            Node("arm", TOKEN, "A", [inner, Node("expr", TOKEN, None, [empty])]),
            Node("arm", TOKEN, "B", [name("other")])]})
        branch = Node("if", TOKEN, None, [name("test")], {"body": [outer], "else": [name("no")], "arms": None})
        loop = Node("while", TOKEN, None, [name("again")], {"body": [], "else": None})
        return [branch, loop, name("last")], spawn, dropped

    def test_each_node_once_in_the_order_of_its_first_visit(self):
        roots, spawn, dropped = self.tree()
        got = list(every(roots))
        self.assertEqual(len(got), len({id(node) for node in got}))
        same(self, got, first_visits(reference_every(roots)))
        self.assertNotIn(id(dropped), {id(node) for node in got})
        # Arms nested two deep were read four times.
        self.assertGreater(len(list(reference_every(roots))), len(got))
        self.assertEqual([id(node) for node in reference_every(roots)].count(id(spawn)), 4)

    def test_spawned_calls_are_the_spawns_of_every(self):
        roots, spawn, _ = self.tree()
        same(self, spawned_calls(roots), [spawn])
        same(self, spawned_calls(roots), first_visits(reference_spawned_calls(roots)))
        same(self, spawned_calls([]), [])

    def test_walks_stay_lazy(self):
        roots, spawn, _ = self.tree()
        walk = spawned_calls(roots + [None])  # a walk to the end would fail on the last root
        self.assertIs(next(walk), spawn)
        self.assertIs(next(every(roots + [None])), roots[0])

    def test_roots_are_left_as_they_were(self):
        roots, _, _ = self.tree()
        before = list(roots)
        list(every(roots)), list(spawned_calls(roots))
        self.assertEqual(roots, before)


class ProgramWalkTest(unittest.TestCase):
    def test_checked_and_lowered_functions(self):
        checker, diagnostics = load(NESTED)
        self.assertEqual(diagnostics, [])
        checked = [node.children for node in checker.program.children if node.kind in {"fn", "test"}]
        spawns = repeated = 0
        for roots in checked:
            got, want = list(every(roots)), list(reference_every(roots))
            same(self, got, first_visits(want))
            same(self, spawned_calls(roots), first_visits(reference_spawned_calls(roots)))
            spawns += len(list(spawned_calls(roots)))
            repeated += len(want) - len(got)
        self.assertEqual(spawns, 2)
        self.assertGreater(repeated, 0)  # the arms of run() were read up to four times
        ir = lower(checker)
        self.assertTrue(ir.task_functions)
        for function in ir.functions.values():
            same(self, every(function.children), first_visits(reference_every(function.children)))
            same(self, spawned_calls(function.children), first_visits(reference_spawned_calls(function.children)))
        names = [node.attrs["task_spawn"][0] for name in sorted(ir.task_functions)
                 for node in spawned_calls(ir.functions[name].children)]
        self.assertEqual(names, ["a", "b"])

    def test_extern_reach_reads_each_function_once(self):
        checker, diagnostics = load(NESTED)
        self.assertEqual(diagnostics, [])
        ir = lower(checker)
        owners = {id(function.children): name for name, function in ir.functions.items()}
        reads = {}

        def counted(roots):
            reads[owners[id(roots)]] = reads.get(owners[id(roots)], 0) + 1
            return every(roots)

        with mock.patch.object(task_loans, "every", counted):
            self.assertIsNone(refuse_extern(ir))
        # Two spawned callees and two rounds each: once for its indirect calls, once for function values.
        self.assertTrue(any(name.endswith("apply") for name in reads), reads)
        self.assertLessEqual(max(reads.values()), 2, reads)
        self.assertEqual(set(reads), set(ir.functions))


class ErrorOrderTest(unittest.TestCase):
    reference = {"every": reference_every, "spawned_calls": reference_spawned_calls}

    def test_pointer_of_the_first_spawn_in_source_order(self):
        got = told(POINTERS)
        self.assertEqual(got, told(POINTERS, **self.reference))
        self.assertEqual(got[0], "E304")
        self.assertIn("Ptr(u8) is not task.Givable: it is a C pointer", got[1])
        self.assertEqual(got[3], POINTERS[:POINTERS.index("len(p)\n")].count("\n") + 1)

    def test_extern_of_the_first_task_in_source_order(self):
        got = told(EXTERN)
        self.assertEqual(got, told(EXTERN, **self.reference))
        self.assertEqual(got[0], "E305")
        self.assertIn("Task first reaches the C function abs", got[1])

    def test_program_without_faults(self):
        self.assertIsNone(told(NESTED))
        self.assertIsNone(told(NESTED, **self.reference))


if __name__ == "__main__":
    unittest.main()
