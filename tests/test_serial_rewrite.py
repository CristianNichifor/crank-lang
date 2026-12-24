"""The module rewrite checks local names and binds namespaces in one walk, with the same answers."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from crank_lang.frontend import modules
from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import ModuleLoader

HEAD = 'import "core:text"\nfn helper() -> i32 { return 1 }\n'
# Shadowing (E205, E293) is reported before any namespace fault of the same declaration,
# wherever each is written; an earlier declaration's fault still comes first.
FIRST_DIAGNOSTIC = {
    "shadow after bad member": (HEAD + "fn main() {\n    let a = text.nope(1)\n    let helper = 2\n}\n",
                                ("E205", "Local name helper shadows a module symbol", 5, 9)),
    "namespace shadow after bad member": ('import "core:text"\nfn main() {\n    let a = text.nope(1)\n    let text = 2\n}\n',
                                          ("E293", "Local name text shadows an imported namespace", 4, 9)),
    "bad member alone": ('import "core:text"\nfn main() {\n    let a = text.nope(1)\n}\n',
                         ("E204", "nope is not exported by core:text", 3, 18)),
    "unknown namespace then loop name": (HEAD + "fn main() {\n    let a = nope.Thing { x: 1 }\n    for helper in 0..3 { }\n}\n",
                                         ("E205", "Local name helper shadows a module symbol", 5, 9)),
    "location arguments then shadow": ('import "base:source"\nfn helper() -> i32 { return 1 }\n'
                                       "fn main() {\n    let a = source.location(1)\n    let helper = 2\n}\n",
                                       ("E205", "Local name helper shadows a module symbol", 5, 9)),
    "type parameter": (HEAD + "type Box(comptime helper: Type) { v: helper }\nfn main() { }\n",
                       ("E205", "Local name helper shadows a module symbol", 3, 19)),
    "type parameter before bad field": (HEAD + "type Box(comptime helper: Type) { v: text.Nope }\nfn main() { }\n",
                                        ("E205", "Local name helper shadows a module symbol", 3, 19)),
    "parameter before bad parameter type": (HEAD + "fn other(helper: i32, b: text.Nope) -> i32 { return helper }\nfn main() { }\n",
                                            ("E205", "Local name helper shadows a module symbol", 3, 10)),
    "test block": (HEAD + 'test "t" {\n    let a = text.nope(1)\n    let helper = 2\n}\n',
                   ("E205", "Local name helper shadows a module symbol", 5, 9)),
    "earlier declaration wins": (HEAD + "fn first() { let a = text.nope(1) }\nfn second() { let helper = 2 }\n",
                                 ("E204", "nope is not exported by core:text", 3, 27)),
}
CLEAN = ('import "core:text"\nimport "base:source"\n'
         "type Pair { left: i32, right: i32 }\n"
         "fn helper(pair: Pair) -> i32 { return pair.left + pair.right }\n"
         "fn main() {\n    let where = source.location()\n    let empty = text.Text { }\n"
         "    let n = helper(Pair { left: 1, right: 2 })\n    print(where, n)\n}\n")


def walk_calls(run, entry):
    """Calls of each walk of modules.py on nodes of the entry file."""
    counts = {}
    def profile(frame, event, arg):
        code = frame.f_code
        if event == "call" and code.co_filename == modules.__file__ and code.co_name in (
                "verify_local", "bind_namespace_members", "rewrite"):
            node = frame.f_locals.get("node") or frame.f_locals.get("n")
            if node.token.file == str(entry):
                counts[code.co_name] = counts.get(code.co_name, 0) + 1
    sys.setprofile(profile)
    try: result = run()
    finally: sys.setprofile(None)
    return counts, result


def names(node, found):
    if node.kind in {"name", "literal", "record"}: found.append((node.kind, node.value, node.token.line, node.token.col))
    for child in node.children: names(child, found)
    for key in ("params", "body", "else", "arms"):
        for child in node.attrs.get(key, ()): names(child, found)
    for child in node.attrs.get("fields", {}).values(): names(child, found)
    return found


class SerialRewriteTest(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.folder = Path(holder.name).resolve()

    def entry(self, text, name="main.crk"):
        path = self.folder / name
        path.write_text(text)
        return path

    def test_first_diagnostic_keeps_its_code_message_and_place(self):
        for label, (text, expected) in FIRST_DIAGNOSTIC.items():
            with self.subTest(label):
                with self.assertRaises(Fault) as caught:
                    ModuleLoader().discover(self.entry(text))
                d = caught.exception.diagnostic
                self.assertEqual((d.code, d.message, d.token.line, d.token.col), expected)
                self.assertEqual(Path(d.token.file).name, "main.crk")

    def test_module_with_a_namespace_is_walked_twice_not_three_times(self):
        entry = self.entry(CLEAN)
        # Both walks settle a bare name or literal without a call: with a call for each, the calls are the nodes.
        with patch.object(modules, "_PLAIN_LEAVES", frozenset()):
            counts, _ = walk_calls(lambda: ModuleLoader().discover(entry), entry)
        self.assertNotIn("verify_local", counts)
        self.assertGreater(counts["bind_namespace_members"], 0)
        # Binding drops the namespace names it replaces, so it never visits more nodes than the rewrite.
        self.assertLessEqual(counts["bind_namespace_members"], counts["rewrite"])

    def test_module_without_a_namespace_keeps_the_single_check(self):
        entry = self.entry("fn helper() -> i32 { return 1 }\nfn main() {\n    let n = helper()\n    print(n)\n}\n")
        counts, _ = walk_calls(lambda: ModuleLoader().discover(entry), entry)
        self.assertNotIn("bind_namespace_members", counts)
        self.assertGreater(counts["verify_local"], 0)
        with self.assertRaises(Fault) as caught:
            ModuleLoader().discover(self.entry("fn helper() -> i32 { return 1 }\nfn main() {\n    let helper = 2\n}\n", "other.crk"))
        self.assertEqual(caught.exception.diagnostic.code, "E205")

    def test_bound_names_spellings_and_identities_are_exact(self):
        entry = self.entry(CLEAN)
        loader = ModuleLoader(stable_identities=True)
        loader.discover(entry)
        own = [unit for unit in loader.units if unit.attrs["module_id"] == 0]
        self.assertEqual([(unit.kind, unit.value) for unit in own], [("type", "Pair"), ("fn", "helper"), ("fn", "main")])
        main = own[-1]
        found = names(main, [])
        # source.location() is the file name and the place of `location`, never the folder.
        self.assertIn(("literal", "main.crk:6:24", 6, 32), found)
        text_symbol = loader.scopes[str(entry)][0]["text"][1]["Text"]
        self.assertRegex(text_symbol, r"^m\d+__Text$")
        self.assertIn(("record", text_symbol, 7, 22), found)
        self.assertEqual(loader.type_spellings[text_symbol], "Text")
        self.assertIn(("name", "helper", 8, 13), found)
        self.assertIn(("record", "Pair", 8, 20), found)
        for unit in own:
            self.assertEqual(unit.attrs["source_declaration_id"][-1], unit.value)
            self.assertEqual(len(unit.attrs["source_body_sha256"]), 64)
        # A second fresh load gives the same trees: nothing of the walk outlives its loader.
        again = ModuleLoader(stable_identities=True)
        again.discover(entry)
        self.assertEqual([unit.dump() for unit in loader.units], [unit.dump() for unit in again.units])

    def test_checked_program_has_no_diagnostics(self):
        # Text has private fields (E206 in the checker), so the checked program leaves that line out.
        _, _, diagnostics, _ = ModuleLoader().load(self.entry(CLEAN.replace("    let empty = text.Text { }\n", "")))
        self.assertEqual([(d.code, d.message) for d in diagnostics], [])


if __name__ == "__main__":
    unittest.main()
