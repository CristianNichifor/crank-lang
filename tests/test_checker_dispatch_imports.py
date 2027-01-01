"""Common scalar checks avoid repeated imports inside call and assignment dispatch."""
import builtins
from collections import Counter
import unittest
from unittest.mock import patch

from crank_lang.frontend import frontend


class DispatchImports(unittest.TestCase):
    def checked(self, source):
        requests = Counter()
        original = builtins.__import__

        def observe(name, globals=None, locals=None, fromlist=(), level=0):
            if globals is vars(frontend):
                for member in fromlist or ():
                    requests[(name, member)] += 1
            return original(name, globals, locals, fromlist, level)

        with patch.object(builtins, "__import__", observe):
            program, _, checker, errors = frontend.compile_source(source)
        self.assertEqual(errors, [])
        return requests, program, checker

    def test_scalar_calls_and_assignments_skip_specialized_handlers(self):
        source = """fn same(x: i32, y: i32) -> i32 { return x + y }
fn main() {
    mut n = 0
""" + "    n = same(n, 1) + same(n, 3)\n" * 50 + "}\n"
        requests, program, _ = self.checked(source)
        self.assertEqual(requests["crank_lang.frontend.error_handlers", "builtin_result"], 0)
        self.assertEqual(requests["crank_lang.frontend.key_policies", "check_call"], 0)
        self.assertEqual(requests["crank_lang.frontend.key_policies", "validate_declarations"], 0)
        self.assertEqual(requests["crank_lang.semantics.ownership", "owns"], 0)
        assignments = program.children[-1].children[1:]
        self.assertEqual(len(assignments), 50)
        self.assertTrue(all("replaces_owner" not in a.attrs for a in assignments))

    def test_policies_validate_even_when_unused_and_calls_still_dispatch(self):
        policy = """fn hash_key(n: i32) -> u64 { return 1 }
fn equal_key(x: i32, y: i32) -> bool { return x == y }
keypolicy Index(i32) { hash: hash_key, equal: equal_key }
"""
        requests, _, _ = self.checked(policy + "fn main() { assert(key_equal(Index, 2, 2)) }")
        self.assertEqual(requests["crank_lang.frontend.key_policies", "check_call"], 1)
        self.assertEqual(requests["crank_lang.frontend.key_policies", "validate_declarations"], 1)
        invalid = policy.replace("y: i32", "y: u32") + "fn main() {}"
        self.assertIn("E184", [d.code for d in frontend.compile_source(invalid)[3]])

    def test_builtin_and_declared_error_results(self):
        source = """import "base:mem"
fn make() -> mem.Error!void {
    mut heap = system_allocator()
    let bytes = try buffer(u8, mut heap, 4)
}
fn main() -> mem.Error!void { try make() }
"""
        requests, program, _ = self.checked(source)
        self.assertEqual(requests["crank_lang.frontend.error_handlers", "builtin_result"], 1)
        make = next(n for n in program.children if n.value == "make")
        call = make.children[1].children[0].children[0]
        self.assertEqual(call.attrs["resolved"].size, make.attrs["return"].size)

    def test_owner_replacement_is_still_marked(self):
        source = """type Box { values: Buffer(i32) }
fn replace(box: mut Box, items: Buffer(i32)) { box.values = move items }
"""
        requests, program, _ = self.checked(source)
        assignment = program.children[-1].children[0]
        self.assertTrue(assignment.attrs["replaces_owner"])
        self.assertEqual(requests["crank_lang.semantics.ownership", "owns"], 1)
