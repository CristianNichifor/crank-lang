"""The namespace pass of ModuleLoader.visit: one dispatch per node, the same symbols and the same faults."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from crank_lang.frontend.frontend import Fault, Ty
from crank_lang.frontend.modules import ModuleLoader

ROOT = Path(__file__).resolve().parents[1]

SHAPES = ("pub type Point { x: i32, y: i32 }\n"
          "pub type Pair(comptime T: Type) { left: T, right: T }\n"
          "pub fn make(x: i32, y: i32) -> Point { return Point { x: x, y: y } }\n"
          "pub fn pick(comptime T: Type, pair: Pair(T)) -> T { return pair.left }\n")

QUALIFIED = ('import "core:option"\n'
             "import shapes.{Point, Pair, make, pick}\n"
             "fn find(value: i32) -> option.Option(i32) {\n"
             "    if value > 2 { return option.Option.Some(value) }\n"
             "    return option.Option.None\n"
             "}\n"
             "fn main() {\n"
             "    mut total: i32 = 0\n"
             "    match find(5) {\n"
             "        option.Option.Some(n) { total += n }\n"
             "        option.Option.None { total += 100 }\n"
             "    }\n"
             "    total += option.unwrap_or(i32, find(1), 7)\n"
             "    let point: Point = make(30, 1)\n"
             "    let pair = Pair(i32) { left: point.x, right: point.y }\n"
             "    total += pick(i32, pair)\n"
             "    print(total)\n"
             "}\n")


def nodes(node, seen):
    """Every node the namespace pass reaches from one declaration."""
    if id(node) in seen: return
    seen[id(node)] = node
    for child in node.children: nodes(child, seen)
    for key in ("params", "type_params", "body", "else", "arms"):
        for child in node.attrs.get(key, ()): nodes(child, seen)
    for child in (node.attrs.get("fields") or {}).values(): nodes(child, seen)


class NamespacePassTest(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.folder = Path(holder.name).resolve()

    def write(self, name, text):
        path = self.folder / name
        path.write_text(text)
        return path

    def fault(self, text, **files):
        for name, source in files.items(): self.write(f"{name}.crk", source)
        with self.assertRaises(Fault) as raised:
            ModuleLoader().discover(self.write("main.crk", text))
        found = raised.exception.diagnostic
        return found.code, found.message, found.token.line

    def units(self, text=QUALIFIED):
        self.write("shapes.crk", SHAPES)
        loader = ModuleLoader()
        loader.discover(self.write("main.crk", text))
        return loader, {unit.value: unit for unit in loader.units if unit.kind == "fn"}

    def test_qualified_generic_types_and_calls_resolve_to_the_exports(self):
        loader, functions = self.units()
        found = functions["find"].attrs["return"]
        self.assertTrue(found.name.startswith("@template_"), found)
        self.assertTrue(found.name.endswith("_Option"), found)
        self.assertEqual(found.args, (Ty("i32"),))
        reached = {}
        nodes(functions["main"], reached)
        nodes(functions["find"], reached)
        names = {node.value for node in reached.values() if node.kind == "name"}
        # No namespace survives as a value, and every member of one is the exporter's symbol.
        self.assertNotIn("option", names)
        for export in ("unwrap_or", "pick", "make"):
            self.assertTrue(any(name.startswith("m") and name.endswith(f"__{export}") for name in names), names)
            self.assertNotIn(export, names)
        arms = [node for node in reached.values() if node.kind == "arm"]
        self.assertEqual(len(arms), 2)
        for arm in arms: self.assertEqual(arm.attrs["enum"], found.name)
        records = [node for node in reached.values() if node.kind == "record"]
        self.assertTrue(records and all(record.value.startswith("@template_") for record in records), records)

    def test_the_program_runs_with_the_specialized_exports(self):
        self.write("shapes.crk", SHAPES)
        entry = self.write("main.crk", QUALIFIED)
        ran = subprocess.run([sys.executable, str(ROOT / "crank.py"), "run", str(entry)],
                             capture_output=True, text=True, cwd=ROOT)
        self.assertEqual((ran.returncode, ran.stdout), (0, "42\n"), ran.stderr)

    def test_a_namespace_as_a_plain_argument_is_still_refused(self):
        # The name is a leaf that binds nothing; the rewrite still reports it.
        self.assertEqual(self.fault('import "core:option"\nfn main() {\n    print(option)\n}\n'),
                         ("E294", "Namespace option is not a value", 3))

    def test_locals_that_shadow_a_namespace_or_a_symbol_are_refused(self):
        self.assertEqual(self.fault('import "core:option"\nfn main() {\n    let option = 1\n    print(option)\n}\n'),
                         ("E293", "Local name option shadows an imported namespace", 3))
        self.assertEqual(self.fault('import "core:option"\nfn twice(option: i32) -> i32 { return option * 2 }\n'
                                    "fn main() { print(twice(1)) }\n"),
                         ("E293", "Local name option shadows an imported namespace", 2))
        self.assertEqual(self.fault('import "core:option"\nfn helper() -> i32 { return 1 }\n'
                                    "fn main() {\n    let helper = 2\n    print(helper)\n}\n"),
                         ("E205", "Local name helper shadows a module symbol", 4))

    def test_shadowing_is_reported_before_a_later_namespace_fault(self):
        self.assertEqual(self.fault('import "core:option"\nfn helper() -> i32 { return 1 }\n'
                                    "fn main() {\n    let helper = 2\n    print(option.missing(helper))\n}\n"),
                         ("E205", "Local name helper shadows a module symbol", 4))

    def test_unknown_members_and_namespaces_keep_their_faults(self):
        self.assertEqual(self.fault('import "core:option"\nfn main() {\n    print(option.missing(1))\n}\n'),
                         ("E204", "missing is not exported by core:option", 3))
        self.assertEqual(self.fault("fn main() {\n    let found: nowhere.Thing = 1\n}\n")[:1], ("E294",))
        self.assertEqual(self.fault('import "core:option"\nfn main() {\n'
                                    "    match 1 {\n        option.Missing.Some(n) { print(n) }\n    }\n}\n")[:2],
                         ("E204", "Missing is not exported by core:option"))

    def test_an_imported_module_is_strict_about_unknown_names(self):
        self.assertEqual(self.fault("import lib.{f}\nfn main() { print(f()) }\n",
                                    lib="pub fn f() -> i32 { return nope() }\n"),
                         ("E101", "Unknown function nope in this module", 1))
        self.assertEqual(self.fault("import lib.{f}\nfn main() { print(f()) }\n",
                                    lib="pub fn f() -> i32 {\n    let made = Nope { x: 1 }\n    return 1\n}\n"),
                         ("E102", "Unknown record Nope in this module", 2))
        self.assertEqual(self.fault("import lib.{f}\nfn main() { print(f()) }\n",
                                    lib="pub fn f(value: Nope) -> i32 { return 1 }\n"),
                         ("E102", "Unknown type Nope in this module", 1))

    def test_the_binding_walk_enters_every_node_but_plain_leaves(self):
        """Deterministic work: a name or literal child without attributes is not entered, every other node is."""
        entry = self.write("main.crk", 'import "core:option"\n'
                                       "type Point { x: i32, y: i32 }\n"
                                       "fn sum(a: i32, b: i32, c: i32) -> i32 {\n"
                                       "    let d = a + b * c - 2\n"
                                       "    let point = Point { x: d, y: 4 }\n"
                                       "    if point.x > 3 { return d + a + b + c + 1 }\n"
                                       "    return option.unwrap_or(i32, option.Option.Some(d), 7)\n"
                                       "}\n"
                                       "fn main() { print(sum(1, 2, 3)) }\n")
        entered = set()
        def record(frame, event, argument):
            code = frame.f_code
            if event == "call" and code.co_name == "bind_namespace_members" and code.co_filename.endswith("modules.py"):
                entered.add(id(frame.f_locals["n"]))
        loader = ModuleLoader()
        sys.setprofile(record)
        try: loader.discover(entry)
        finally: sys.setprofile(None)
        reached = {}
        for unit in loader.units:
            if unit.token.file == str(entry): nodes(unit, reached)
        # A member that named an export is a name with a generated symbol now; it was entered as a member.
        def generated(node): return node.kind == "name" and (node.value.startswith("@") or "__" in node.value)
        plain = {id(child) for node in reached.values() for child in node.children
                 if child.kind in {"name", "literal"} and not child.children and not child.attrs and not generated(child)}
        self.assertGreater(len(plain), 12)
        self.assertFalse(plain & entered)
        missed = [node for key, node in reached.items() if key not in entered and key not in plain]
        self.assertEqual(missed, [])
        self.assertEqual(sorted(node.value.split("_")[-1] for node in reached.values() if generated(node) and id(node) in entered),
                         ["Option", "or"])


if __name__ == "__main__":
    unittest.main()
