"""Check compiler DWARF locations through defer registration, without external tools."""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from tools.checks.conformance import checked
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.direct_wasm.wasm_code import IF
from crank_lang.backends.direct_wasm.wasm_dwarf import source_bindings, append_dwarf
from tools.profiling.wasm_instruction_profile import sections

PROGRAM = """fn remember(n: mut i32, by: i32) { n += by }

export extern "C" fn entry(n: i32) -> i32 {
    let before = n + 4
    mut counter = before
    defer remember(mut counter, 1)
    if n > 0 {
        let inner = n + 5
        defer remember(mut counter, inner)
        counter += inner
    }
    let after = counter + 1
    return after
}
"""


class DeferredCallLocations(unittest.TestCase):
    def setUp(self):
        with TemporaryDirectory() as work:
            path = Path(work) / "main.crk"
            path.write_text(PROGRAM, encoding="utf-8")
            self.backend = DirectWasmBackend(checked(path))
            self.backend.trap_reports = self.backend.line_table = True
            self.backend.dwarf_slots = {}
            self.binary, _ = self.backend.generate()
            self.bindings = source_bindings(self.backend)

    def info(self):
        result = append_dwarf(self.binary, self.bindings, location_events=self.backend.location_events,
                              inline_sources=self.backend.inline_sources())
        self.assertTrue(result.startswith(self.binary))
        return sections(result)[-1][1]

    def test_locals_survive_top_level_and_nested_registrations(self):
        info = self.info()
        for name in (b"before", b"counter", b"inner", b"after"):
            self.assertIn(b"\x08" + name + b"\0", info)
        declarations = self.bindings[b"entry"][0]
        paths = {name: stores for name, _, stores, _ in declarations.values()}
        self.assertEqual(paths[b"inner"], [(IF,)])
        self.assertEqual(paths[b"after"], [()])

    def test_unmatched_assignment_still_hides_the_affected_location(self):
        declarations = self.bindings[b"entry"][0]
        for name, _, stores, _ in declarations.values():
            if name == b"inner":
                stores.append(stores[0])
        info = self.info()
        self.assertNotIn(b"\x08inner\0", info)
        self.assertIn(b"\x08after\0", info)

    def test_unrecognized_statement_still_blocks_scope_reconstruction(self):
        fn = self.backend.ir.functions["entry"]
        defer = next(node for node in fn.children if node.kind == "defer")
        defer.kind = "unknown"
        self.assertEqual(source_bindings(self.backend)[b"entry"][0], {})
