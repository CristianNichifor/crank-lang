"""A Direct Wasm pass hands the next one the instructions its code decodes to."""
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from crank_lang.backends.direct_wasm import direct_wasm, wasm_code
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from tools.checks.conformance import checked

SOURCE = """fn total(items: []i32, limit: i32) -> i32 {
    mut sum = 0
    mut at: usize = 0
    while at < items.len and sum < limit {
        if !(items[at] > 3) { sum += items[at] }
        at += 1
    }
    return sum
}
fn main() -> i32 {
    let items = [4]i32 { 1, 7, 2, 3 }
    return total(view(items), 5) + total(view(items), 9)
}
"""


class DecodeHandoffTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(folder.cleanup)
        source = Path(folder.name, "handoff.crk")
        source.write_text(SOURCE)
        cls.ir = checked(source)

    def build(self, **flags):
        wasm_code._DECODED.clear()
        backend = DirectWasmBackend(self.ir)
        for name, value in flags.items():
            setattr(backend, name, value)
        return backend.generate()[0]

    def test_every_handed_list_is_what_decoding_gives(self):
        remember, handed = wasm_code._remember, set()

        def checked_remember(code, instructions):
            self.assertEqual(list(instructions), wasm_code._decode(code))
            handed.add(code)
            remember(code, instructions)
        real = wasm_code.branch_and_exits, wasm_code.complement_tests
        for flags in ({}, {"trap_reports": True}, {"trap_reports": True, "line_table": True}):
            with (mock.patch.object(wasm_code, "_remember", checked_remember),
                  mock.patch.object(direct_wasm, "_remember", checked_remember)):
                self.build(**flags)
        for rewrite in real:
            outputs = []
            with mock.patch.object(direct_wasm, rewrite.__name__, side_effect=lambda code: outputs.append(
                    (code, rewrite(code))) or outputs[-1][1], __name__=rewrite.__name__):
                self.build()
            changed = [after for before, after in outputs if after != before]
            self.assertTrue(changed and handed.issuperset(changed), rewrite.__name__)

    def test_the_module_does_not_depend_on_what_was_handed_on(self):
        for flags in ({}, {"trap_reports": True, "line_table": True}):
            handed = self.build(**flags)
            with (mock.patch.object(wasm_code, "_remember", lambda code, instructions: None),
                  mock.patch.object(direct_wasm, "_remember", lambda code, instructions: None)):
                self.assertEqual(handed, self.build(**flags))


if __name__ == "__main__":
    unittest.main()
