"""Deprecation warnings of docs/reference/collections.md: E808 value.method() by default, E807 export on request."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from crank_lang.frontend import modules

ROOT = Path(__file__).resolve().parents[1]

LIBRARY = """export fn double(value: i32) -> i32 { return value * 2 }
export(core) fn hidden() -> i32 { return 1 }
pub fn triple(value: i32) -> i32 { return value * 3 }
// export in a comment and "export" in text are not declarations
"""
ENTRY = """import library.{double,triple}
import "core:utf8"
enum Signal { Ready(i32), Idle }
fn main() -> utf8.Error!void {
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
        (self.root / 'library.crk').write_text(LIBRARY.replace('export(core)', 'pub(package)'))
        self.entry = self.root / 'entry.crk'
        self.entry.write_text(ENTRY)

    def warnings(self):
        loader = modules.ModuleLoader()
        loader.record_method_calls = True
        loader.discover(self.entry)
        return [(d.code, Path(d.token.file).name, d.token.line, d.hint) for d in loader.deprecations()]

    def test_export_warns_e298_and_suggests_pub(self):
        found = [w for w in self.warnings() if w[0] == 'E807']
        self.assertEqual([w[1:3] for w in found], [('library.crk', 1)])
        self.assertEqual(found[0][3], 'Write pub')

    def test_method_call_warns_e299_but_namespace_and_variant_calls_do_not(self):
        found = [w for w in self.warnings() if w[0] == 'E808']
        self.assertEqual([w[1:3] for w in found], [('entry.crk', 7)])
        self.assertIn('double(value, ...)', found[0][3])

    def test_calls_without_a_plain_form_do_not_warn(self):
        self.entry.write_text("""import "core:host" as core_host
import "project:library"
trait Source { fn fill(self: mut Self) -> u32 }
type One { n: u32 }
impl Source for One { fn fill(self: mut One) -> u32 { return self.n } }
fn args(n: u32) -> u32 { return n + 1 }
fn through(comptime T: Type, x: mut T) -> u32 where T: Source { return Source.fill(mut x) }
fn local(os: u32) -> u32 { return os.args() }
fn main(host: Host) -> !void {
    mut space = system_allocator()
    let found = try os.args(host, mut space)
    mut one = One { n: local(1) }
    print(Source.fill(mut one) + through(One, mut one))
    print(time.now(time.test_clock()))
    print(library.double(2))
    return
}
""")
        self.assertEqual([w[1:3] for w in self.warnings() if w[0] == 'E808'], [('entry.crk', 8)])
        checked = subprocess.run([sys.executable, str(ROOT / 'crank'), 'check', str(self.entry)],
                                 capture_output=True, text=True)
        self.assertEqual((checked.returncode, checked.stderr.count('E808')), (0, 1), checked.stdout + checked.stderr)
        rewritten = subprocess.run([sys.executable, str(ROOT / 'crank'), 'fix-imports', '--calls', str(self.entry)],
                                   capture_output=True, text=True)
        self.assertEqual(rewritten.returncode, 0, rewritten.stdout + rewritten.stderr)
        self.assertIn('return args(os)', self.entry.read_text())
        self.assertIn('Source.fill(mut one)', self.entry.read_text())

    def test_export_core_suggests_pub_package(self):
        source = 'export(core) fn hidden() -> i32 { return 1 }\n'
        loader = modules.ModuleLoader()
        loader.sources = {str(self.root / 'scoped.crk'): source}
        warning, = loader.deprecations()
        self.assertEqual((warning.code, warning.hint), ('E807', 'Write pub(package)'))

    def test_bundled_core_is_exempt(self):
        loader = modules.ModuleLoader()
        loader.record_method_calls = True
        entry = self.root / 'only_core.crk'
        entry.write_text('import "core:utf8"\nfn main() -> !void { try utf8.validate([1]u8 {65})\n return }\n')
        loader.discover(entry)
        self.assertEqual(loader.deprecations(), [])

    def test_method_calls_warn_by_default_exports_on_request_and_never_fail(self):
        run = lambda *flags: subprocess.run(
            [sys.executable, str(ROOT / 'crank'), 'check', *flags, str(self.entry)],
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
