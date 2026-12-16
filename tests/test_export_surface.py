"""The export surface describes the exports once; each generated interface file is a function of it."""
import importlib
import json
from pathlib import Path
import tempfile
import unittest

from crank_lang.backends.c.backend import CBackend, module_header
from crank_lang.frontend.modules import compile_path

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / 'tests/fixtures/export-surface'


def emitter(files, entry, *, trap_hook=False, no_trap=False):
    """A C emitter for the library in files, as build makes it but without a compiler."""
    with tempfile.TemporaryDirectory() as folder:
        for name, text in files.items():
            path = Path(folder) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        _, checker, diagnostics, _ = compile_path(str(Path(folder) / entry))
        assert not diagnostics, diagnostics
        found = CBackend(checker)
        found.trap_hook, found.no_trap = trap_hook, no_trap
        found.export_source = (checker.source_folder, checker.source_collections)
        found.surface
        return found


def library(module, constant):
    value = getattr(importlib.import_module(module), constant)
    files = value if isinstance(value, dict) else {'lib.crk': value}
    return files, 'lib.crk' if 'lib.crk' in files else next(iter(files))


class ModuleHeader(unittest.TestCase):
    def test_module_h_is_what_the_generators_before_the_surface_wrote(self):
        """module-headers.json holds the text from before the surface, per test library, trap hook and --no-trap."""
        expected = json.loads((FIXTURES / 'module-headers.json').read_text())
        self.assertEqual(len(expected), 36)
        for key, text in expected.items():
            module, constant, flags = key.rsplit('.', 2)
            with self.subTest(key):
                files, entry = library(module, constant)
                self.assertEqual(module_header(emitter(files, entry, trap_hook=flags[0] == '1', no_trap=flags[1] == '1')), text)


TWO_MODULES = {'lib.crk': 'import part.{Point, turn}\n\nexport extern "C" fn flip(p: Point) -> Point { return turn(p) }\n',
               'part.crk': '\npub extern "C" type Point { x: f64, y: f64 }\npub fn turn(p: Point) -> Point { return Point { x: p.y, y: p.x } }\n'}


class SourceLines(unittest.TestCase):
    def test_each_item_names_its_file_from_the_root_folder_and_its_line(self):
        surface = emitter(TWO_MODULES, 'lib.crk').surface
        self.assertEqual([(item.file, item.line) for item in (*surface.functions, *surface.records)], [('lib.crk', 3), ('part.crk', 2)])

    def test_no_file_name_is_a_path_of_this_machine(self):
        for module, constant in (('tests.test_reproducible_builds', 'PROGRAM'), ('tests.test_reproducible_builds', 'LIBRARY')):
            surface = emitter(*library(module, constant)).surface
            for item in (*surface.functions, *surface.records, *surface.errors):
                self.assertFalse(Path(item.file).is_absolute(), item)


if __name__ == '__main__':
    unittest.main()
