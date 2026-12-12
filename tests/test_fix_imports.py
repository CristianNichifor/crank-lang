"""crank fix-imports: selective core.* imports become qualified collection imports."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from crank_lang.tooling import fix_imports

ROOT = Path(__file__).resolve().parents[1]

LEGACY = """import core.utf8.{validate}
import core.owned_list.{List,new,push,len}

type Holder { len: usize }

fn count(items: List(i32)) -> usize { return items.len() }

fn main() -> !void {
    try validate([1]u8 {65})
    mut items: List(i32) = new(i32)
    try items.push(4)
    try push(mut items, 5)
    let holder = Holder { len: count(items) }
    if holder.len != len(items) { return }
    return
}
"""

QUALIFIED = """import "core:utf8"
import "core:owned_list"

type Holder { len: usize }

fn count(items: owned_list.List(i32)) -> usize { return owned_list.len(items) }

fn main() -> !void {
    try utf8.validate([1]u8 {65})
    mut items: owned_list.List(i32) = owned_list.new(i32)
    try owned_list.push(items, 4)
    try owned_list.push(mut items, 5)
    let holder = Holder { len: count(items) }
    if holder.len != owned_list.len(items) { return }
    return
}
"""


class FixImportsTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def write(self, name, text):
        path = self.root / name
        path.write_text(text)
        return path

    def test_calls_rewrites_local_method_calls_to_the_same_ir(self):
        path = self.write('calls.crk', 'fn twice(v: i32) -> i32 { return v * 2 }\n'
                          'fn main() -> !void {\n    let x: i32 = 3\n'
                          '    print(x.twice())\n    print([2]i32 {1, 2}.view().len)\n    return\n}\n')
        before = fix_imports.ir_sha256(path)
        self.assertEqual(fix_imports.fix_file(path, check=True, calls=True), 'would rewrite')
        self.assertEqual(fix_imports.fix_file(path, calls=True), 'rewritten')
        text = path.read_text()
        self.assertIn('print(twice(x))', text)
        self.assertIn('view([2]i32 {1, 2}).len', text)
        self.assertEqual(fix_imports.ir_sha256(path), before)
        self.assertEqual(fix_imports.fix_file(path, calls=True), 'unchanged')

    def test_rewrites_imports_types_calls_and_method_calls(self):
        self.assertEqual(fix_imports.rewrite_source(LEGACY, self.write('legacy.crk', LEGACY)), QUALIFIED)

    def test_rewrite_is_idempotent(self):
        path = self.write('legacy.crk', LEGACY)
        once = fix_imports.rewrite_source(LEGACY, path)
        self.assertEqual(fix_imports.rewrite_source(once, path), once)

    def test_rewritten_file_lowers_to_the_same_ir(self):
        path = self.write('echo.crk', 'import core.utf8.{validate}\n'
                          'fn main() -> !void { try validate([1]u8 {65})\n return }\n')
        before = fix_imports.ir_sha256(path)
        self.assertEqual(fix_imports.fix_file(path), 'rewritten')
        self.assertIn('import "core:utf8"', path.read_text())
        self.assertIn('utf8.validate(', path.read_text())
        self.assertEqual(fix_imports.ir_sha256(path), before)
        self.assertEqual(fix_imports.fix_file(path), 'unchanged')

    def test_qualifies_record_patterns_to_the_same_ir(self):
        path = self.write('pattern.crk', 'import core.bytes.{Statistics,inspect}\n'
                          'fn main() { let data = [2]u8 {49, 50}\n'
                          '    let Statistics {bytes: n, lines: l, digits: d, checksum: c} = inspect(data)\n'
                          '    print(n + d) }\n')
        before = fix_imports.ir_sha256(path)
        self.assertEqual(fix_imports.fix_file(path), 'rewritten')
        self.assertIn('let core_bytes.Statistics {bytes: n,', path.read_text())
        self.assertEqual(fix_imports.ir_sha256(path), before)

    def test_rewrites_a_library_whose_exports_have_no_c_signature(self):
        path = self.write("library.crk", "import core.mem.{Error}\n"
                          "export fn save(xs: mut Buffer(u8)) -> Error!void { try buffer_push(mut xs, 1) }\n"
                          "export fn size(xs: ref Buffer(u8)) -> usize { return xs.len }\n")
        self.assertEqual(fix_imports.fix_file(path), "rewritten")
        self.assertIn("-> mem.Error!void", path.read_text())

    def test_check_reports_without_writing(self):
        source = 'import core.utf8.{validate}\nfn main() -> !void { try validate([1]u8 {65})\n return }\n'
        path = self.write('echo.crk', source)
        run = lambda *flags: subprocess.run(
            [sys.executable, str(ROOT / 'crank'), 'fix-imports', *flags, str(self.root)],
            capture_output=True, text=True)
        pending = run('--check')
        self.assertEqual((pending.returncode, path.read_text()), (1, source), pending.stdout)
        self.assertIn('would rewrite', pending.stdout)
        self.assertEqual(run().returncode, 0)
        self.assertEqual(run('--check').returncode, 0)

    def test_a_taken_namespace_gets_an_alias(self):
        source = ('import core.utf8.{validate}\n'
                  'fn main() -> !void { let utf8 = [1]u8 {65}\n try validate(utf8)\n return }\n')
        rewritten = fix_imports.rewrite_source(source, self.write('alias.crk', source))
        self.assertIn('import "core:utf8" as core_utf8\n', rewritten)
        self.assertIn('try core_utf8.validate(utf8)', rewritten)

    def test_refuses_a_namespace_conflict_it_cannot_resolve(self):
        source = ('import core.utf8.{validate}\n'
                  'fn main() -> !void { let utf8 = [1]u8 {65}\n let core_utf8 = 1\n try validate(utf8)\n return }\n')
        path = self.write('conflict.crk', source)
        with self.assertRaisesRegex(fix_imports.Refusal, 'utf8 and core_utf8 are already names'):
            fix_imports.rewrite_source(source, path)
        output = []
        self.assertEqual(fix_imports.fix_imports([str(path)], out=output.append), 2)
        self.assertEqual(path.read_text(), source)
        self.assertTrue(output[0].startswith('refused: '), output)

    def test_local_core_directory_is_not_a_collection(self):
        (self.root / 'core').mkdir()
        self.write('core/utf8.crk', 'export fn validate() -> i32 { return 1 }\n')
        source = 'import core.utf8.{validate}\nfn main() -> i32 { return validate() }\n'
        self.assertEqual(fix_imports.rewrite_source(source, self.write('local.crk', source)), source)


if __name__ == '__main__':
    unittest.main()
