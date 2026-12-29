"""Small CLI and loader contracts without lowering or emitting a program."""
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from crank_lang.frontend import modules, target_files


class ColdDiscoveryTests(unittest.TestCase):
    def test_frontend_failure_skips_lowering_and_output_codec(self):
        # A fresh process matters because other tests already use these modules.
        probe = """
import sys
sys.path.insert(0, ".")
import crank
from types import SimpleNamespace
diagnostic = SimpleNamespace(render=lambda *_: "bad input", issue=lambda: {"code": "E101"})
result = crank.evaluate("", "check", compiled=(None, SimpleNamespace(functions={}), [diagnostic]))
assert result["diagnostics"] == ["bad input"] and result["stdout_base64"] == ""
assert "crank_lang.ir.ir" not in sys.modules
assert "base64" not in sys.modules
"""
        process = subprocess.run([sys.executable, "-I", "-S", "-c", probe],
                                 cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=30)
        self.assertEqual(process.returncode, 0, process.stderr)

    def visit_chain(self, loader, leaf):
        self.entry = Path("root.crk").resolve()
        loader.inline_sources = {
            self.entry: 'import "core:text"\n',
            modules.BUNDLED_CORE / "text.crk": f'import "core:{leaf}"\n',
            modules.BUNDLED_CORE / f"{leaf}.crk": "",
        }
        loader.visit(self.entry, entry=True)

    def test_unrestricted_import_does_not_inspect_bundled_ancestry(self):
        loader = modules.ModuleLoader()
        with patch.object(loader, "_file_in_bundled_folder") as inspected:
            self.visit_chain(loader, "bytes")
            inspected.assert_not_called()

    def test_restricted_module_keeps_outer_import_location(self):
        loader = modules.ModuleLoader()
        self.visit_chain(loader, "net")
        self.assertEqual(loader.target_restricted_imports["core:net"].file, str(self.entry))

    def test_rejected_platform_keeps_the_import_path(self):
        loader = modules.ModuleLoader(platform="windows-msvc")
        with patch.dict(target_files.HOST_MODULE_PLATFORMS, {"core:bytes": ("other",)}):
            with self.assertRaises(modules.Fault) as caught:
                self.visit_chain(loader, "bytes")
        self.assertEqual(caught.exception.diagnostic.code, "E208")
        self.assertIn("core:text imports core:bytes", str(caught.exception))

    def test_module_resolution_normalizes_type_sharing_and_qualifies_private_types(self):
        path = Path("private.crk").resolve()
        source = "type Detail { value: i32 }\nfn sample(data: []u8, item: Detail) {}\n"
        loader = modules.ModuleLoader()
        loader.inline_sources[path] = source
        program = modules._parse_module(path, source)
        data, item = program.children[1].attrs["params"]
        original = data.attrs["type"]
        with patch.object(modules, "_parse_module", return_value=program):
            loader.visit(path)
        self.assertEqual(data.attrs["type"], original)
        self.assertIsNot(data.attrs["type"], original)
        self.assertIsNot(data.attrs["type"].elem, original.elem)
        # Parser singletons in a serial load must not leak into joined
        # declarations. Each transported tree has its own copy.
        from crank_lang.frontend.frontend import VOID
        self.assertEqual(program.children[1].attrs["return"], VOID)
        self.assertIsNot(program.children[1].attrs["return"], VOID)
        self.assertEqual(item.attrs["type"].name, "m0__Detail")
