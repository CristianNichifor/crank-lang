"""Raw pointer accesses that alias, and native builds in folders with odd names."""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from crank_lang.backends.c.native_build import host_target, rule_prerequisites

ROOT = Path(__file__).resolve().parents[1]
CAST = '''import "base:c"

fn g(p: MutPtr(i32), q: MutPtr(f32)) -> i32 {
    unsafe {
        c.write(p, 5)
        c.write(q, 2.0 as f32)
        return c.read(p)
    }
}

fn put(q: mut []f32) { q[0] = 2.0 as f32 }

fn through_a_slice(p: MutPtr(i32), q: MutPtr(f32)) -> i32 {
    unsafe {
        c.write(p, 5)
        put(mut c.mut_slice_from(q, 1))
        return c.read(p)
    }
}

fn beside_a_view(p: MutPtr(i32), q: MutPtr(f32)) -> i32 {
    unsafe {
        let view = c.slice_from(p, 1)
        c.write(p, 5)
        c.write(q, 2.0 as f32)
        return view[0]
    }
}

fn main() {
    mut b = [2]i32 { 3, 4 }
    unsafe {
        let p = c.pointer_of(mut b)
        let q = c.cast(p, f32)
        print(g(p, q), through_a_slice(p, q), beside_a_view(p, q))
    }
}
'''
SEEN = '1073741824 1073741824 1073741824\n'


class RuleTests(unittest.TestCase):
    def test_the_quoting_of_a_make_rule_is_undone(self):
        rule = 'n: \\\n  /a$$b/c\\ d/e\\#f.h \\\n /it\'s/"q"/g\\h.h /x\\\\\\ y/z.h\n'
        self.assertEqual(rule_prerequisites(rule, []), ['/a$b/c d/e#f.h', '/it\'s/"q"/g\\h.h', '/x\\ y/z.h'])

    def test_an_input_keeps_the_backslash_that_clang_turns_into_a_slash(self):
        self.assertEqual(rule_prerequisites('n: /a/b/m.h /s.h', ['-O2', '/a\\b/m.h']), ['/a\\b/m.h', '/s.h'])


@unittest.skipUnless(shutil.which('clang'), 'clang not installed')
class NativeGapTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def build(self, folder, source, *options):
        folder.mkdir()
        (folder / 'm.crk').write_text(source)
        result = subprocess.run([sys.executable, str(ROOT / 'crank.py'), 'build', str(folder / 'm.crk'), '--release',
                                 '-o', str(folder / 'out'), *options], capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def output(self, program):
        return subprocess.run([str(program)], capture_output=True, text=True, timeout=30).stdout

    def test_a_store_through_a_cast_pointer_is_seen(self):
        self.build(self.root / 'cast', CAST, '--target', 'native')
        self.assertEqual(self.output(self.root / 'cast/out' / host_target().program_name), SEEN)

    def test_emitted_c_sees_it_too(self):
        self.build(self.root / 'c', CAST, '--emit', 'c')
        for compiler in filter(shutil.which, ('gcc', 'clang')):
            with self.subTest(compiler):
                target = host_target()
                program = self.root / target.program_name
                linker = target.link_options() if compiler == 'clang' else []
                subprocess.run([compiler, '-std=c11', '-O2', '-w', str(self.root / 'c/out/module.c'),
                                *linker, *target.math_library(), '-o', str(program)], check=True, timeout=120)
                self.assertEqual(self.output(program), SEEN)

    def test_a_native_build_works_in_a_folder_with_shell_characters(self):
        # Windows reserves double quotes and treats backslashes as separators.
        special = ('a%PATH%b', 'a&b') if sys.platform == 'win32' else ('a"b', 'a\\b')
        for name in ('a$b', "a'b", *special, 'a b#c'):
            with self.subTest(name):
                self.build(self.root / name, 'fn main() { print(1) }\n', '--target', 'native')
                self.assertEqual(self.output(self.root / name / 'out' / host_target().program_name), '1\n')


if __name__ == '__main__': unittest.main()
