"""base: imports only base:, and core: imports only base: and core: (docs/reference/collections.md)."""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crank_lang.frontend.modules import (  # noqa: E402
    BASE_MODULES, COMPILER_MODULES, ModuleLoader, _parse_module, parse_import)

CORE, BASE = ROOT / "core", ROOT / "base"


def base_files():
    """The files behind base:, wherever they stand: some are still in core/."""
    loader = ModuleLoader()
    return {loader.resolve_import(CORE / "map.crk", f"base:{name}").resolve() for name in BASE_MODULES}


def climbing(path, allowed, source=None):
    """The imports of a module that name a file outside allowed. A spelling cannot hide one: the file counts."""
    loader = ModuleLoader()
    program = _parse_module(path, path.read_text() if source is None else source)
    names = [parse_import(node)[0] for node in program.children if node.kind == "import"]
    return [name for name in names if name not in COMPILER_MODULES and loader.resolve_import(path, name).resolve() not in allowed]


class LibraryLayerTests(unittest.TestCase):
    def test_each_layer_imports_only_itself_and_those_below(self):
        base = base_files()
        library = {path.resolve() for folder in (CORE, BASE) for path in folder.rglob("*.crk")}
        # A file that is new in base/ belongs to the layer, listed or not.
        for path in sorted(base | set(BASE.rglob("*.crk"))):
            with self.subTest(path.relative_to(ROOT)): self.assertEqual(climbing(path, base), [])
        for path in sorted(library - base):
            with self.subTest(path.relative_to(ROOT)): self.assertEqual(climbing(path, library), [])

    def test_an_import_of_a_higher_layer_is_found(self):
        base = base_files()
        source = 'import "base:mem"\nimport "base:c"\nimport "core:text"\nimport "core:pool"\nimport core.map.{Map}\n'
        # core:pool is another name of base:pool.
        self.assertEqual(climbing(BASE / "task.crk", base, source), ["core:text", "core.map"])


if __name__ == "__main__":
    unittest.main()
