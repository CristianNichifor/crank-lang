"""One declaration scan can prove uniqueness, no graph edges and no views."""
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Checker, compile_source
from crank_lang.tooling.lsp_server import Server
from tools.bench.profile_lsp_modules import trace_modules


class Counted(list):
    visits = 0

    def __iter__(self):
        for entry in super().__iter__():
            self.visits += 1
            yield entry


class UnitVariants(unittest.TestCase):
    def checked(self, source, reuse):
        prove = Checker._unit_variants
        scans = []

        def observed(declaration):
            declaration.children = variants = Counted(declaration.children)
            scans.append(variants)
            return prove(declaration) if reuse else None

        with patch.object(Checker, "_unit_variants", staticmethod(observed)):
            program, _, checker, found = compile_source(source)
        self.assertIsNone(checker._enum_tags)
        visits = [variants.visits for variants in scans]  # AST serialization also iterates the fields.
        return program.dump(), [(d.code, d.message, d.hint, d.token.start) for d in found], visits

    def test_unit_error_and_enum_reuse_the_declaration_scan_through_constructor_lookup(self):
        for kind in ("enum", "error"):
            with self.subTest(kind=kind):
                source = f"{kind} Word {{ First, Next, Last }}\nfn pick() -> Word {{ return Word.Last }}"
                baseline = self.checked(source, False)
                current = self.checked(source, True)
                self.assertEqual(current[:2], baseline[:2])
                self.assertEqual(current[1], [])
                self.assertEqual(current[2], [3])
                self.assertEqual(baseline[2], [15 if kind == "error" else 12])

    def test_mixed_payloads_and_invalid_declarations_keep_diagnostic_order_and_sites(self):
        for declaration, code in (
                ("enum Word { First, First }", "E104"),
                ("enum Word { First, Next(Word) }", "E121"),
                ("error Word { First, Bad { text: str } }", "E310"),
                ("enum Word { First, Next([]u8), Owned(Buffer(u8)) }", "E713")):
            with self.subTest(declaration=declaration):
                source = declaration + "\nfn main() {}"
                baseline = self.checked(source, False)
                current = self.checked(source, True)
                self.assertEqual(current[:2], baseline[:2])
                self.assertIn(code, [d[0] for d in current[1]])

    def test_cold_open_reuses_imported_variants_and_rechecks_after_edit(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root / "crank.toml").write_text("")
            worker, main = root / "worker.crk", root / "main.crk"
            worker.write_text('pub error Error { First, Last }\n')
            text = 'import "core:option"\nimport "project:worker"\nfn main() { print(error_message(worker.Error.Last)) }\n'
            main.write_text(text)
            params = {"textDocument": {"uri": main.as_uri()},
                      "position": {"line": 2, "character": text.splitlines()[2].index("Last")}}
            def opened(stores):
                server = Server(io.BytesIO(), stores=stores)
                server.handle({"method": "textDocument/didOpen", "params": {
                    "textDocument": {"uri": main.as_uri(), "text": text}}})
                return server

            prove = Checker._unit_variants
            seen = []
            def record(declaration):
                tags = prove(declaration)
                if declaration.token.file == str(worker): seen.append(tags)
                return tags

            with patch.object(Checker, "_unit_variants", staticmethod(record)), trace_modules(root) as modules:
                server = opened(2)
            for name in ("worker.crk", "main.crk"):
                self.assertGreater(modules[name]["Checker._unit_variants"]["calls"], 0)
            self.assertTrue(modules["main.crk"]["Lowerer.specialize"]["functions"])
            self.assertGreaterEqual(seen.count({"First": 1, "Last": 2}), 2)
            for changed in (False, True):
                if changed: worker.write_text('pub error Error {\nLast, First }\n')
                answer = server.handle({"method": "textDocument/definition", "params": params})
                fresh = opened(0)
                self.assertEqual(answer, fresh.definition(params))
                self.assertEqual(server.published[str(main)], fresh.published[str(main)])
                self.assertEqual(answer[0]["range"]["start"]["line"], int(changed))
