"""Owned lowering consumes generic functions too, and the program is that of a copy of each."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend import generic_data
from crank_lang.frontend.frontend import Fault, Node, clone_ast
from crank_lang.incremental.semantic_dependencies import _RecordingLoader
from crank_lang.ir.ir import lower

ROOT = Path(__file__).resolve().parents[1]
SOURCE = """
type Box(comptime T: Type) { value: T }
fn wrap(comptime T: Type, value: T) -> Box(T) { return Box(T) { value: value } }
fn open(comptime T: Type, box: Box(T)) -> T {
    if false { return open(T, box) }
    return box.value
}
fn plain(n: i32) -> i32 { return open(i32, wrap(i32, n)) }
fn main() -> i32 { return plain(3) + (open(i64, wrap(i64, 4)) as i32) }
"""


def generic(node):
    return node.kind == "fn" and any(p.attrs.get("comptime") for p in node.attrs["params"])


def mutable(root):
    """id -> each node, list and dictionary that root reaches."""
    found, pending = {}, [root]
    while pending:
        value = pending.pop()
        if isinstance(value, (Node, list, dict)):
            if id(value) in found: continue
            found[id(value)] = value
        if isinstance(value, Node): pending += [value.children, value.attrs]
        elif isinstance(value, dict): pending += value.values()
        elif isinstance(value, (list, tuple)): pending += value
    return found


def shared(declarations):
    """The pairs of declarations that reach one mutable object, so that a change of one would change the other."""
    owners, pairs = {}, []
    for declaration in declarations:
        for key in mutable(declaration):
            owner = owners.setdefault(key, declaration)
            if owner is not declaration: pairs.append((owner.value, declaration.value))
    return pairs


class ConsumedGenericFunctionTests(unittest.TestCase):
    def path(self, source):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "main.crk"
        path.write_text(source)
        return path

    def owned(self, path, observe=None):
        """The program of the owned path; observe sees the declarations before and after generic data."""
        real = generic_data.GenericData.run

        def run(data, *args, **options):
            before = list(data.program.children)
            if observe is not None and data.templates: observe("before", before)
            result = real(data, *args, **options)
            if observe is not None and data.templates: observe("after", result[0].children)
            return result
        with patch.object(generic_data.GenericData, "run", run):
            loader = _RecordingLoader()
            loader.discover(path)
            loader._unexposed_generic_data = True  # as a session that keeps no parse of this program
            return loader._check_and_lower_owned_fresh()

    def copied(self, path):
        _, checker, diagnostics, _ = _RecordingLoader().load(path)
        self.assertEqual(diagnostics, [])
        return lower(checker)

    def test_a_generic_function_is_consumed_and_the_program_stays(self):
        path, seen = self.path(SOURCE), {}
        ir = self.owned(path, lambda when, nodes: seen.setdefault(when, nodes))
        after = {id(node) for node in seen["after"]}
        generics = [node for node in seen["before"] if generic(node)]
        self.assertEqual([node.value for node in generics], ["wrap", "open"])
        self.assertTrue(all(id(node) in after for node in generics))
        self.assertEqual(ir.dump(), self.copied(path).dump())

    def test_the_public_path_still_copies(self):
        path, cloned = self.path(SOURCE), []
        with patch.object(generic_data, "clone_ast", lambda node: cloned.append(getattr(node, "value", None)) or clone_ast(node)):
            self.copied(path)
            self.assertLessEqual({"wrap", "open", "plain"}, set(cloned))
            cloned.clear()
            self.owned(path)
            self.assertTrue({"wrap", "open", "plain"}.isdisjoint(cloned))

    def test_declarations_of_a_parsed_program_share_nothing_that_changes(self):
        paths = [self.path(SOURCE), ROOT / "applications/graph_analyzer/main.crk",
                 ROOT / "benchmarks/edit-reuse/workload/main.crk", *sorted((ROOT / "tests/pass").glob("*generic*.crk"))]
        generics = 0

        def observe(when, nodes):
            nonlocal generics
            generics += sum(map(generic, nodes))
            self.assertEqual(shared(nodes), [], when)
        for path in paths:
            try: self.owned(path, observe)
            except Fault: pass
        self.assertGreater(generics, 20)

    def test_the_search_finds_a_shared_object(self):
        # The control of the test above: one body in two declarations, then one attribute.
        found = []

        def plant(when, nodes):
            if when != "before": return
            functions = {node.value: node for node in nodes if node.kind == "fn"}
            self.assertEqual(shared(nodes), [])
            body = functions["plain"].children
            functions["plain"].children = functions["wrap"].children
            found.append(shared(nodes))
            functions["plain"].children = body
            functions["plain"].attrs["note"] = functions["open"].attrs["params"]
            found.append(shared(nodes))
            del functions["plain"].attrs["note"]
        self.owned(self.path(SOURCE), plant)
        self.assertIn(("wrap", "plain"), found[0])
        self.assertIn(("open", "plain"), found[1])


if __name__ == "__main__":
    unittest.main()
