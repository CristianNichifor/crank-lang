"""One host token may not reach two tasks through two parameters of a call (task_loans.TokenPairs)."""
import tempfile
import unittest
from pathlib import Path

from crank_lang.frontend.frontend import Fault
from crank_lang.incremental.module_store import ModuleStore
from crank_lang.incremental.module_unit import WholeProgram
from tools.checks.conformance import checked

LIBRARY = """import "core:host"
pub error Error { include task.Error }
pub type Pair { a: host.Stream, b: host.Stream }
pub type Options { depth: u64 }
pub type Out { stream: ref host.Stream, options: ref Options }
fn say(stream: ref host.Stream) -> bool { return host.can_write(stream) }
pub fn both(left: ref host.Stream, right: ref host.Stream, ex: task.Executor) -> Error!void {
    try task_scope tasks = task.scope(ex, task.Policy.join_all) {
        let a = try spawn tasks, say(left)
        let b = try spawn tasks, say(right)
    }
}
pub fn spawner(left: ref host.Stream, right: ref host.Stream, ex: task.Executor) -> Error!void {
    try task_scope tasks = task.scope(ex, task.Policy.join_all) {
        let a = try spawn tasks, say(left)
        print(say(right))
    }
}
pub fn in_turn(left: ref host.Stream, right: ref host.Stream, ex: task.Executor) -> Error!void {
    try task_scope tasks = task.scope(ex, task.Policy.join_all) {
        let a = try spawn tasks, say(left)
        let done = try task.join(move a)
        let b = try spawn tasks, say(right)
    }
}
pub fn records(left: Out, right: Out, ex: task.Executor) -> Error!void { try both(left.stream, right.stream, ex) }
pub fn first(left: ref host.Stream, unused: ref host.Stream, right: ref host.Stream, ex: task.Executor) -> Error!void {
    try both(left, right, ex)
}
"""
SHARED = "let o = lib.Options { depth: 1 } try lib.records(lib.Out { stream: ref s, options: ref o }, lib.Out { stream: ref %s, options: ref o }, ex)"
REFUSED = ("try lib.both(s, s, ex)", "try lib.spawner(s, s, ex)", "try lib.first(s, t, s, ex)", "try lib.both(pair.a, pair.a, ex)",
           "try lib.both(list[1], list[1], ex)", "let k = ref s try lib.both(k, s, ex)", SHARED % "s")
ACCEPTED = ("try lib.both(s, t, ex)", "try lib.in_turn(s, s, ex)", "try lib.first(s, s, t, ex)", "try lib.both(pair.a, pair.b, ex)",
            "try lib.both(list[0], list[1], ex)", SHARED % "t")


class StreamAliasTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.main = self.root / "main.crk"
        (self.root / "lib.crk").write_text(LIBRARY, encoding="utf-8")

    def write(self, body):
        self.main.write_text('import "core:host"\nimport "project:lib"\nfn go(s: ref host.Stream, t: ref host.Stream, pair: ref lib.Pair, '
                             f"list: []host.Stream, ex: task.Executor) -> lib.Error!void {{ {body} }}\nfn main() {{ }}\n", encoding="utf-8")

    def code(self, check):
        try: check()
        except Fault as fault: return fault.diagnostic.code
        except WholeProgram as reason:  # the store hands a fault on to the check of the whole program
            return reason.__cause__.diagnostic.code if isinstance(reason.__cause__, Fault) else str(reason)
        return "ok"

    def test_a_call_gives_no_token_to_two_tasks(self):
        for bodies, code in ((REFUSED, "E172"), (ACCEPTED, "ok")):
            for body in bodies:
                with self.subTest(body=body):
                    self.write(body)
                    self.assertEqual(self.code(lambda: checked(self.main)), code)

    def test_the_interface_of_a_module_carries_the_pairs(self):
        self.write(ACCEPTED[0])
        store = ModuleStore(self.main)
        store.check_modules()
        for bodies, code in ((REFUSED, "E172"), (ACCEPTED, "ok")):
            for body in bodies:
                with self.subTest(body=body):
                    self.write(body)
                    self.assertEqual(self.code(store.check_modules), code)
        # The importer is checked again when only what the callee does with its tasks changed.
        self.write("try lib.in_turn(s, s, ex)")
        self.assertEqual(self.code(store.check_modules), "ok")
        (self.root / "lib.crk").write_text(LIBRARY.replace("        let done = try task.join(move a)\n", ""), encoding="utf-8")
        self.assertEqual(self.code(store.check_modules), "E172")


if __name__ == "__main__": unittest.main()
