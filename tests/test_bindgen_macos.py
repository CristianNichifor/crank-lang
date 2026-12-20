"""Experimental Darwin bindings. Cross-linking alone cannot establish runtime support."""
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c import native_build
from crank_lang.backends.c.backend import CBackend, module_header
from crank_lang.frontend.c_interop import foreign_header_probe, foreign_prototype
from crank_lang.frontend.modules import compile_path
from crank_lang.tooling.bindgen import Unmapped, generate

ARCHES = ('arm64', 'x86_64')


@unittest.skipUnless(shutil.which('clang'), 'needs clang')
class MacOSBindings(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        (self.folder / 'detail.h').write_text('''
struct item {
    unsigned char mark;
    _Alignas(16) unsigned long count;
    long long ticks;
};
''')
        self.header = self.folder / 'api.h'
        self.header.write_text('''#include "detail.h"
enum sequence { Initial = 0xffffffffu, Following };
typedef int (*action)(int);
const struct item *current(void);
int apply(const struct item *saved, struct item it, enum sequence n, action callback);
''')

    def emit(self, target):
        text, skipped = generate(self.header, flags=['--target=' + target], experimental_macos=True,
                                 base=self.folder)
        self.assertEqual(skipped, [])
        self.assertIn('const Following: usize = 4294967296', text)
        self.assertIn('n: usize', text)
        self.assertIn('align(16) count: usize', text)
        self.assertIn('ticks: i64', text)
        self.assertIn('NullablePtr(item)', text)
        source = self.folder / 'client.crk'
        source.write_text('import "base:c"\n' + text + '''
extern "C" fn step(x: i32) -> i32 { return x + 1 }

export extern "C" fn run_client() -> i32 {
    unsafe {
        let saved = current()
        let value = Item { mark: 1, count: 39, ticks: 1 }
        return apply(saved, value, Following, c.function_of(step))
    }
}
''')
        _, checker, diagnostics, _ = compile_path(source, target='native')
        self.assertFalse(diagnostics, diagnostics)
        emitter = CBackend(checker)
        code, _ = emitter.generate()
        (self.folder / 'module.c').write_text(code)
        (self.folder / 'module.h').write_text(module_header(emitter))
        (self.folder / 'module.imports.h').write_text(emitter.foreign_header())
        declarations = [foreign_prototype(fn, fn.attrs['c_symbol']) + ';'
                        for fn in emitter.foreign_functions.values()]
        return foreign_header_probe(declarations, emitter.c_records, [self.header])

    def test_header_probe_compares_layout_callback_and_enum(self):
        for arch in ARCHES:
            target = arch + '-apple-macos11'
            with self.subTest(target=target):
                probe = self.emit(target)
                command = ['clang', '--target=' + target, '-ffreestanding', '-nostdlibinc',
                           '-std=c11', '-Werror', '-fsyntax-only', '-x', 'c', '-']
                subprocess.run(command, input=probe, text=True, check=True)
                # The generated imports header defines the same struct tags as api.h,
                # so compare its declarations in an independent translation unit.
                subprocess.run(command, cwd=self.folder, input='''#include "module.imports.h"
#include "module.h"
const struct item *current(void);
int apply(const struct item *, struct item, unsigned long, int (*)(int));
int run_client(void);
_Static_assert(offsetof(struct item, count) == 16, "count offset");
_Static_assert(offsetof(struct item, ticks) == 24, "ticks offset");
''', text=True, check=True)
                for name, old, new, error in (
                    ('detail.h', '_Alignas(16)', '_Alignas(8)', 'item.count offset'),
                    ('api.h', '(*action)(int)', '(*action)(double)', 'conflicting types'),
                    ('api.h', 'enum sequence n', 'unsigned long long n', 'conflicting types'),
                ):
                    path = self.folder / name
                    original = path.read_text()
                    with self.subTest(change=new):
                        try:
                            path.write_text(original.replace(old, new))
                            result = subprocess.run(command, input=probe, text=True, capture_output=True)
                            self.assertNotEqual(result.returncode, 0)
                            self.assertIn(error, result.stderr)
                        finally:
                            path.write_text(original)

    def test_rejects_unverified_targets_and_layouts(self):
        for target in ('arm64-apple-macosx11-simulator', 'arm64-apple-ios14.0', 'arm64-apple-macosxfoo'):
            with self.subTest(target=target), self.assertRaises(Unmapped):
                generate(self.header, flags=['--target=' + target], experimental_macos=True)
        self.header.write_text('''
enum debt { First = -(1LL << 40), Last = 0 };
enum debt balance(enum debt amount);
struct __attribute__((packed)) Entry { unsigned char mark; unsigned long count; };
int read_entry(struct Entry value);
''')
        for arch in ARCHES:
            flags = ['--target=' + arch + '-apple-macosx11.0']
            with self.subTest(arch=arch):
                with self.assertRaises(Unmapped):
                    generate(self.header, flags=flags)
                for flag in ('-fpack-struct=1', '-U__ENVIRONMENT_MAC_OS_X_VERSION_MIN_REQUIRED__'):
                    with self.subTest(flag=flag), self.assertRaisesRegex(Unmapped, 'cannot verify the LP64 ABI'):
                        generate(self.header, flags=[*flags, flag], experimental_macos=True)
                text, skipped = generate(self.header, flags=flags, experimental_macos=True)
                self.assertNotIn('extern "C"', text)
                self.assertNotIn('const First', text)
                self.assertTrue(any(line.startswith('balance:') for line in skipped), skipped)
                self.assertIn('read_entry: struct Entry uses packed layout', skipped)

    def link_client(self, arch, driver):
        self.emit(arch + '-apple-macosx11.0')
        (self.folder / 'api.c').write_text('''#include "api.h"
#include "module.h"
static const struct item original = {1, 39, 1};
const struct item *current(void) { return &original; }
int apply(const struct item *saved, struct item it, enum sequence n, action callback) {
    if (saved != &original || n != Following || saved->count != it.count) return -1;
    return callback(it.mark + it.count + it.ticks);
}
int main(void) { return run_client() == 42 ? 0 : 1; }
''')

        def run(*args):
            subprocess.run(args, cwd=self.folder, check=True, timeout=120)

        run(*driver, '-std=c11', '-O2', '-c', 'api.c', '-o', 'api.o')
        ar = ['zig', 'ar'] if driver[0] == 'zig' else ['ar']
        archive = self.folder / (arch + '.a')
        run(*ar, 'rcs', archive, 'api.o')
        for library in (self.folder / 'api.o', archive):
            with self.subTest(library=library.name), tempfile.TemporaryDirectory() as staging:
                inputs = native_build._macho_object_inputs([library], arch)
                staged = native_build.stage_foreign_objects(inputs, staging)
                run(*driver, '-std=c11', '-O2', 'module.c', *staged, '-o', 'client')
                native_build.verify_foreign_inputs(inputs)
                header = (self.folder / 'client').read_bytes()[:16]
                self.assertEqual(header[:4], b'\xcf\xfa\xed\xfe')
                self.assertEqual(int.from_bytes(header[4:8], 'little'),
                                 0x0100000c if arch == 'arm64' else 0x01000007)
                self.assertEqual(int.from_bytes(header[12:], 'little'), 2)  # MH_EXECUTE
                if sys.platform == 'darwin' and arch == platform.machine():
                    subprocess.run([self.folder / 'client'], check=True, timeout=10)

    @unittest.skipUnless(shutil.which('zig'), 'needs Zig for the Darwin headers and linker')
    def test_cross_link_generated_client(self):
        for arch in ARCHES:
            with self.subTest(arch=arch):
                cpu = 'aarch64' if arch == 'arm64' else arch
                self.link_client(arch, ['zig', 'cc', '-target', cpu + '-macos.11.0'])

    @unittest.skipUnless(sys.platform == 'darwin', 'requires native Darwin execution')
    def test_call_generated_client(self):
        arch = platform.machine()
        self.assertIn(arch, ARCHES)
        # CI runs Homebrew Clang directly, outside the Apple driver shim.
        self.link_client(arch, ['clang', '--target=' + arch + '-apple-macosx11.0',
                                '-isysroot', native_build.macos_sdk()])
