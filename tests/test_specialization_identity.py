"""Specialization lookup follows declared compile-time order and probes once per request."""
from dataclasses import replace
import unittest

from crank_lang.frontend.frontend import compile_source
from crank_lang.ir.ir import Lowerer, _lower_owned_fresh
from tools.bench.edit_support import canonical_ir_sha256


SOURCE = """
fn choose(comptime T: Type, comptime N: usize, first: T, second: T) -> T {
    if N == 0 { return first }
    return second
}
fn twice(comptime T: Type, x: T) -> T { return choose(T, 1, x, x) }
fn main() -> i32 {
    let a = choose(i32, 0, 1, 2)
    let b = choose(i32, 1, 1, 2)
    let c = choose(i32, 1, a, b)
    return twice(i32, c)
}
"""


class SpecializationIdentityTests(unittest.TestCase):
    def checked(self):
        _, _, checker, diagnostics = compile_source(SOURCE)
        self.assertEqual(diagnostics, [])
        return checker

    def test_repeated_hits_do_not_revisit_runtime_parameters(self):
        lowerer = Lowerer(self.checked())
        reference = lowerer.lower()
        reads = []

        class Parameters(tuple):
            def __iter__(self):
                reads.append(1)
                return super().__iter__()

        signature = lowerer.function_signatures["choose"]
        lowerer.function_signatures["choose"] = replace(signature, params=Parameters(signature.params))
        reads.clear()
        actual = []
        for (name, identity), key in tuple(lowerer.specializations.items()):
            if name == "choose":
                actual.append(key)
                for _ in range(10):
                    self.assertEqual(lowerer.specialize(name, dict(reversed(identity))), key)
        self.assertEqual(len(set(actual)), 2)
        self.assertEqual(len(reads), 0)
        self.assertEqual(canonical_ir_sha256(reference), canonical_ir_sha256(_lower_owned_fresh(self.checked())))

    def test_one_lookup_per_request(self):
        class Counted(dict):
            probes = 0

            def get(self, key, default=None):
                self.probes += 1
                return super().get(key, default)

            def __contains__(self, key):
                self.probes += 1
                return super().__contains__(key)

            def __getitem__(self, key):
                self.probes += 1
                return super().__getitem__(key)

        lowerer = Lowerer(self.checked())
        table = lowerer.specializations = Counted()
        lowerer.lower()
        # One main, four calls to choose and one to twice.
        self.assertEqual(table.probes, 6)
        self.assertEqual(len(table), 4)
