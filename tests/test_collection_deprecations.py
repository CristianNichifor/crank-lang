"""Deprecation warnings of docs/COLLECTIONS.md: E808 value.method() by default, E807 export on request."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import modules

ROOT = Path(__file__).resolve().parents[1]

LIBRARY = """export fn double(value: i32) -> i32 { return value * 2 }
export(core) fn hidden() -> i32 { return 1 }
pub fn triple(value: i32) -> i32 { return value * 3 }
// export in a comment and "export" in text are not declarations
"""
ENTRY = """import library.{double,triple}
import "core:utf8"
enum Signal { Ready(i32), Idle }
fn main() -> !void {
    let text = "export"
    try utf8.validate([1]u8 {65})
    let ready = Signal.Ready(4.double())
    let plain = triple(double(2))
    return
}
"""


class CollectionDeprecationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / 'library.uni').write_text(LIBRARY.replace('export(core)', 'pub(package)'))
        self.entry = self.root / 'entry.uni'
        self.entry.write_text(ENTRY)

    def warnings(self):
        loader = modules.ModuleLoader()
        loader.record_method_calls = True
        loader.discover(self.entry)
        return [(d.code, Path(d.token.file).name, d.token.line, d.hint) for d in loader.deprecations()]

    def test_export_warns_e298_and_suggests_pub(self):
        found = [w for w in self.warnings() if w[0] == 'E807']
        self.assertEqual([w[1:3] for w in found], [('library.uni', 1)])
        self.assertEqual(found[0][3], 'Write pub')

    def test_method_call_warns_e299_but_namespace_and_variant_calls_do_not(self):
        found = [w for w in self.warnings() if w[0] == 'E808']
        self.assertEqual([w[1:3] for w in found], [('entry.uni', 7)])
        self.assertIn('double(value, ...)', found[0][3])

    def test_export_core_suggests_pub_package(self):
        source = 'export(core) fn hidden() -> i32 { return 1 }\n'
        loader = modules.ModuleLoader()
        loader.sources = {str(self.root / 'scoped.uni'): source}
        warning, = loader.deprecations()
        self.assertEqual((warning.code, warning.hint), ('E807', 'Write pub(package)'))

    def test_bundled_core_is_exempt(self):
        loader = modules.ModuleLoader()
        loader.record_method_calls = True
        entry = self.root / 'only_core.uni'
        entry.write_text('import "core:utf8"\nfn main() -> !void { try utf8.validate([1]u8 {65})\n return }\n')
        loader.discover(entry)
        self.assertEqual(loader.deprecations(), [])

    def test_method_calls_warn_by_default_exports_on_request_and_never_fail(self):
        run = lambda *flags: subprocess.run(
            [sys.executable, str(ROOT / 'uni.py'), 'check', *flags, str(self.entry)],
            capture_output=True, text=True)
        default, loud, silent = run(), run('--deprecations'), run('--no-deprecations')
        self.assertEqual(default.returncode, 0, default.stderr)
        self.assertEqual((default.stderr.count('E807'), default.stderr.count('E808')), (0, 1), default.stderr)
        self.assertEqual(loud.returncode, 0, loud.stderr)
        self.assertEqual((loud.stderr.count('E807'), loud.stderr.count('E808')), (1, 1), loud.stderr)
        self.assertEqual((silent.returncode, 'warning' in silent.stderr), (0, False), silent.stderr)

    def test_library_loaders_collect_nothing_without_an_installed_sink(self):
        loader = modules.ModuleLoader()
        loader.discover(self.entry)
        self.assertEqual(loader.method_calls, [])


if __name__ == '__main__':
    unittest.main()
