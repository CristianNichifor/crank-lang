"""Discovery settles a bare name or literal where its parent is walked, with the result of a call for each."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend import frontend, generic_data, modules
from crank_lang.frontend.frontend import Fault, Node, _statement_bindings
from crank_lang.incremental.incremental_functions import _closed_scalar_node, _raw_ordinary_call
from crank_lang.incremental.semantic_dependencies import _RecordingLoader
from crank_lang.ir.ir import lower

ROOT = Path(__file__).resolve().parents[1]
real_replace = frontend.replace_constant_names


def replace_each(value, constants, substitute_type, shadowed=frozenset()):
    """replace_constant_names with a call for every item of a list."""
    if not isinstance(value, list): return real_replace(value, constants, substitute_type, shadowed)
    out = []
    for item in value:
        out.append(replace_each(item, constants, substitute_type, shadowed))
        if isinstance(item, Node): shadowed = shadowed | (constants.keys() & set(_statement_bindings(item)))
    return out


def without_shortcuts():
    """The walks that call themselves for each leaf."""
    patches = [patch.object(modules, "_PLAIN_LEAVES", frozenset()), patch.object(generic_data, "_BARE_LEAVES", frozenset()),
               patch.object(frontend, "replace_constant_names", replace_each),
               patch.object(modules, "replace_constant_names", replace_each)]
    return patches


def outcome(path):
    """What discovery and checking make of a program: its tree, what it certified, or its fault."""
    loader = _RecordingLoader(stable_identities=True, _certify_source_node=_closed_scalar_node,
                              _certify_source_call=_raw_ordinary_call)
    try:
        program = loader.discover(path)
        names = {id(node): node.value for node in program.children}
        tree = program.dump()
        certified = [sorted(names.get(key, "?") for key in keys) for keys in (loader._closed_source_bodies, loader._scalar_call_bodies)]
        checker, diagnostics = loader.check(program)
        if diagnostics: return tree, certified, repr(diagnostics[0])
        return tree, certified, lower(checker).dump()
    except Fault as error: return repr(error.diagnostic)


class DiscoveryLeavesTests(unittest.TestCase):
    def both(self, path):
        short = outcome(path)
        patches = without_shortcuts()
        for change in patches: change.start()
        try: full = outcome(path)
        finally:
            for change in patches: change.stop()
        return short, full

    def written(self, **sources):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        for name, source in sources.items(): (Path(directory.name) / f"{name}.crk").write_text(source)
        return Path(directory.name) / "main.crk"

    def test_programs_and_faults_are_those_of_a_call_for_each_leaf(self):
        paths = [ROOT / "applications/graph_analyzer/main.crk", ROOT / "benchmarks/edit-reuse/workload/main.crk",
                 *sorted((ROOT / "tests/pass").glob("*.crk"))[::12], *sorted((ROOT / "tests/reject").glob("*.crk"))[::12]]
        faults = certified = 0
        for path in paths:
            with self.subTest(path=path.name):
                short, full = self.both(path)
                self.assertEqual(short, full)
                if type(short) is str: faults += 1
                else: certified += sum(map(len, short[1]))
        self.assertGreater(faults, 0)
        self.assertGreater(certified, 5)

    def test_a_constant_is_hidden_by_what_binds_its_name(self):
        path = self.written(main="""
            const N: i32 = 7
            type Pair { a: i32, b: i32 }
            enum Shape { Dot(i32), Line }
            fn plain() -> i32 { return N }
            fn param(N: i32) -> i32 { return N }
            fn local() -> i32 { let before = N  let N = 1  return before * 10 + N }
            fn taken() -> i32 { let Pair { a: N, b } = Pair { a: 2, b: 3 }  return N + b }
            fn loop() -> i32 { mut sum = N  for N in 0..3 { sum = sum + N }  return sum + N }
            fn main() -> i32 { return plain() + param(1) + local() + taken() + loop() }
        """)
        short, full = self.both(path)
        self.assertEqual(short, full)
        if type(short) is str: self.fail(short)
        functions = {fn["value"]: repr(fn) for fn in short[0]["children"] if fn["kind"] == "fn"}
        self.assertNotIn("'constant_type'", functions["param"])
        for name in ("plain", "local", "loop"): self.assertIn("constant_type", functions[name])

    def test_a_binder_that_is_not_asked_is_noticed(self):
        # The control: without let among the binders the constant takes the place of the local.
        path = self.written(main="const N: i32 = 7\nfn main() -> i32 { let N = 1  return N }")
        short, full = self.both(path)
        self.assertEqual(short, full)
        with patch.object(frontend, "_STATEMENT_BINDERS", frozenset({"param", "destructure"})):
            self.assertNotEqual(outcome(path), full)

    def test_a_namespace_as_a_value_is_still_refused(self):
        path = self.written(main='import "core:text"\nfn main() -> i32 { return 1 + text }')
        short, full = self.both(path)
        self.assertEqual(short, full)
        self.assertIn("E29", short)

    def test_an_imported_name_in_any_place_is_the_name_of_its_module(self):
        path = self.written(other="pub fn one() -> i32 { return 1 }\npub const TWO: i32 = 2",
                            main="import other.{one, TWO}\nfn use(f: ref fn() -> i32) -> i32 { return f() }\n"
                                 "fn main() -> i32 { return use(one) + one() + TWO }")
        short, full = self.both(path)
        self.assertEqual(short, full)
        self.assertIn("m1__one", repr(short))

    def test_an_open_leaf_ends_the_certificate(self):
        # certify_node is asked for each leaf: one that it refuses leaves the body uncertified.
        path = self.written(main="fn sum(a: i32, b: i32) -> i32 { return a + b }\nfn main() -> i32 { return sum(1, 2) }")

        def certified(accepts):
            loader = _RecordingLoader(stable_identities=True, _certify_source_node=accepts, _certify_source_call=_raw_ordinary_call)
            program = loader.discover(path)
            return {node.value for node in program.children if id(node) in loader._closed_source_bodies}
        self.assertIn("sum", certified(_closed_scalar_node))
        self.assertNotIn("sum", certified(lambda node: node.value != "b" and _closed_scalar_node(node)))


if __name__ == "__main__":
    unittest.main()
