"""Private template syntax and caller-specific closure specializations."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from crank_lang.frontend import closures, frontend
from crank_lang.frontend.frontend import Node, Parser, clone_ast
from crank_lang.incremental.module_store import ModuleStore


TEMPLATE = """pub fn apply(comptime T: Type, x: T, f: ref fn(T) -> T) -> T {
    return f(x)
}
"""
CALLER = """import helper.{apply}
fn main() {
    let k: i32 = 2
    print(apply(i32, 3, fn [copy k](x) { return x + k }))
}
"""


class TemplateSnapshots(unittest.TestCase):
    def test_only_plain_tokens_are_shared_with_the_private_snapshot(self):
        fn = Parser(TEMPLATE).program().children[0]
        body = fn.children[0]
        fn.attrs["alias"] = body
        fn.attrs["generated"] = Node("name", frontend.Token("id", "k", 0, 1, 1, 1), "k")
        fn.attrs["generated"].token.made_at = fn.token
        snapshot = frontend._snapshot_template(fn)
        self.assertEqual(snapshot, fn)
        self.assertIsNot(snapshot.attrs, fn.attrs)
        self.assertIs(snapshot.children[0], snapshot.attrs["alias"])
        self.assertIsNot(snapshot.children[0], body)
        self.assertIsNot(snapshot.attrs["generated"].token, fn.attrs["generated"].token)
        if frontend._PRIVATE_REFERENCES and frontend._COPY_ATOMICS_IGNORE_MEMO:
            originals = list(closures._nodes([fn]))
            copies = list(closures._nodes([snapshot]))
            self.assertGreater(len(originals), 4)
            self.assertEqual(sum(a.token is not b.token for a, b in zip(originals, copies)), 1)
        spec = clone_ast(snapshot)
        self.assertIsNot(spec.token, snapshot.token)
        spec.token.line = 88
        self.assertEqual(fn.token.line, 1)
        body.attrs["checked"] = True
        self.assertNotIn("checked", snapshot.children[0].attrs)

    def test_caller_and_template_edits_revert_to_fresh_diagnostics(self):
        with TemporaryDirectory() as folder:
            entry, helper = Path(folder) / "main.crk", Path(folder) / "helper.crk"
            store = ModuleStore(entry)
            for template, caller, valid in (
                (TEMPLATE, CALLER, True),
                (TEMPLATE, CALLER.replace("x + k", "x - k"), True),
                (TEMPLATE, CALLER.replace("copy k", "copy missing"), False),
                (TEMPLATE, CALLER, True),
                ("\n" + TEMPLATE.replace("f(x)", "f(missing)"), CALLER, False),
                (TEMPLATE, CALLER, True),
            ):
                entry.write_text(caller)
                helper.write_text(template)
                result = store.check()
                with patch.object(closures, "_snapshot_template", clone_ast):
                    expected = ModuleStore(entry).check()
                self.assertEqual(result.diagnostics, expected.diagnostics)
                self.assertEqual(result.warnings, expected.warnings)
                self.assertEqual(not result.diagnostics, valid)
