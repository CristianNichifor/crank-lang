"""Every C scalar in both directions, and system libraries called with their real headers checked."""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from crank_lang.backends.c.native_build import host_target, macos_sdk
from crank_lang.frontend.c_interop import C_SCALAR_TYPES
from crank_lang.integer_types import INTEGER_TYPES

ROOT = Path(__file__).resolve().parents[1]
CLANG, GCC, ZLIB = shutil.which('clang'), shutil.which('gcc'), Path('/usr/include/zlib.h')
WINDOWS = sys.platform == 'win32'
# MinGW GCC uses a separate C runtime and SDK from the runner's MSVC toolchain.
COMPILERS = [CLANG] if WINDOWS else [compiler for compiler in (CLANG, GCC) if compiler]
PIC = [] if WINDOWS else ['-fPIC']
SMALL = ('i8', 'i16', 'u8', 'u16', 'usize', 'bool')


def edges(ty):
    if ty == 'bool': return (0, 1)
    row = INTEGER_TYPES[ty]
    return (row.low, -1, 0, 1, row.high) if row.signed else (0, 1, row.high // 2 + 1, row.high)


def c_side(ty):
    """The prototypes of the header, and the definitions."""
    c, table = C_SCALAR_TYPES[ty], ', '.join(f'{value}u' if value > 2**63 else str(value) for value in edges(ty))
    parts = [(f'{c} give_{ty}(size_t at)', f'return table_{ty}[at];'),
             (f'_Bool take_{ty}({c} value, size_t at)', f'return value == table_{ty}[at];'),
             (f'_Bool call_{ty}({c} (*echo)({c}), size_t at)', f'return echo(table_{ty}[at]) == table_{ty}[at];')]
    if ty != 'bool':
        parts += [(f'_Bool same_{ty}(const {c} *values, size_t count)',
                   f'for (size_t i = 0; i < count; i++) if (values[i] != table_{ty}[i]) return 0; return count == {len(edges(ty))};'),
                  (f'void fill_{ty}({c} *values, size_t count)', f'for (size_t i = 0; i < count; i++) values[i] = table_{ty}[i];')]
    return ([head + ';' for head, _ in parts],
            [f'static const {c} table_{ty}[] = {{ {table} }};', *(f'{head} {{ {body} }}' for head, body in parts)])


def crank_side(ty):
    """The imports, and the statements of main."""
    values = ['false', 'true'] if ty == 'bool' else list(map(str, edges(ty)))
    imports = [f'extern "C" fn give_{ty}(at: usize) -> {ty};', f'extern "C" fn take_{ty}(value: {ty}, at: usize) -> bool;',
               f'extern "C" fn call_{ty}(echo: CFn(fn({ty}) -> {ty}), at: usize) -> bool;',
               f'extern "C" fn echo_{ty}(value: {ty}) -> {ty} {{ return value }}']
    body = []
    for at, value in enumerate(values):
        body += [f'assert(give_{ty}({at}) == {value})', f'assert(take_{ty}({value}, {at}))',
                 f'assert(call_{ty}(c.function_of(echo_{ty}), {at}))']
    if ty != 'bool':
        imports += [f'extern "C" fn same_{ty}(values: []{ty}) -> bool;', f'extern "C" fn fill_{ty}(values: mut []{ty});']
        count = len(values)
        body += [f'let sent_{ty} = [{count}]{ty} {{ {", ".join(values)} }}', f'assert(same_{ty}(sent_{ty}[0..{count}]))',
                 f'mut got_{ty} = [{count}]{ty} {{ repeat 7 }}', f'fill_{ty}(mut got_{ty}[0..{count}])', f'assert(got_{ty} == sent_{ty})']
    return imports, body


# The last values travel on the stack, and the record in one register pair.
MIXED_C = ('_Bool mixed(int8_t a, uint16_t b, _Bool c, uint8_t d, size_t e, int16_t f, int8_t g, _Bool h, uint16_t i, int16_t j)',
           'return a == -128 && b == 65535 && c && d == 255 && e == SIZE_MAX && f == -32768 && g == -1 && !h && i == 40000 && j == -2;')
SWAP_C = ('struct Small swap(struct Small s)', 'struct Small r = { s.d, s.c, s.b, s.a, s.e + 1 }; return r;')
MIXED = '''extern "C" type Small { a: i8, b: bool, c: bool, d: i8, e: usize }
extern "C" fn mixed(a: i8, b: u16, third: bool, d: u8, e: usize, f: i16, g: i8, h: bool, i: u16, j: i16) -> bool;
extern "C" fn swap(s: Small) -> Small;
'''
MIXED_BODY = '''assert(mixed(-128, 65535, true, 255, 18446744073709551615, -32768, -1, false, 40000, -2))
let swapped = swap(Small { a: -128, b: true, c: false, d: 127, e: 41 })
assert(swapped.a == 127 and !swapped.b and swapped.c and swapped.d == -128 and swapped.e == 42)'''


LIBRARIES = '''import "base:c"

extern "C" fn strlen(text: Ptr(c.Char)) -> usize;
extern "C" fn qsort(base: MutPtr(c.Opaque), count: usize, size: usize, order: CFn(fn(Ptr(c.Opaque), Ptr(c.Opaque)) -> i32));

extern "C" fn ascending(a: Ptr(c.Opaque), b: Ptr(c.Opaque)) -> i32 {
    unsafe {
        let x = c.read(c.cast(a, i16))
        let y = c.read(c.cast(b, i16))
        if x < y { return -1 }
        if x > y { return 1 }
        return 0
    }
}

fn main() {
    let text = [6]u8 { 99, 114, 97, 110, 107, 0 }
    mut values = [5]i16 { 4, -32768, 32767, -2, 3 }
    unsafe {
        print(strlen(c.cast(c.pointer_of(text), c.Char)))
        qsort(c.cast(c.pointer_of(mut values), c.Opaque), values.len, c.size_of(i16), c.function_of(ascending))
    }
    print(values[0], values[1], values[2], values[3], values[4])
}
'''
CRC = '''import "base:c"

extern "C" fn crc32(start: u64, data: Ptr(u8), count: u32) -> u64;

fn main() {
    let digits = [9]u8 { 49, 50, 51, 52, 53, 54, 55, 56, 57 }
    unsafe { print(crc32(0, c.pointer_of(digits), digits.len as u32)) }
}
'''


# A char pointer in every place a pointer can be: argument, result, local, null and record field.
TEXT_H = 'struct Named { const char *name; size_t size; };\nstruct Named named(void);\nchar *find(const char *name);\n'
TEXT_C = ('struct Named named(void) { return (struct Named){ "crank", 5 }; }\n'
          'char *find(const char *name) { static char text[] = "\\377ok"; return name[0] == 1 ? text : 0; }\n')
TEXT = '''import "base:c"

error Error { include c.Error }

extern "C" type Named { name: Ptr(c.Char), size: usize }
extern "C" fn named() -> Named;
extern "C" fn find(name: Ptr(c.Char)) -> NullableMutPtr(c.Char);
extern "C" fn strlen(text: Ptr(c.Char)) -> usize;
extern "C" fn free(memory: NullableMutPtr(c.Opaque));
extern "C" fn strtoll(text: Ptr(c.Char), end: NullableMutPtr(MutPtr(c.Char)), base: i32) -> c.LongLong;
extern "C" fn llabs(value: c.LongLong) -> c.LongLong;
extern "C" fn strtoull(text: Ptr(c.Char), end: NullableMutPtr(MutPtr(c.Char)), base: i32) -> c.UnsignedLongLong;

fn length(key: u8) -> Error!usize {
    let name = [1]u8 { key }
    unsafe {
        let text = try c.non_null(find(c.cast(c.pointer_of(name), c.Char)))
        let bytes = c.slice_from(c.cast(text, u8), strlen(text) as u64)
        assert_equal(bytes[0], 255)
        return bytes.len
    }
}

fn main() {
    unsafe {
        let found = named()
        assert_equal(strlen(found.name), found.size)
        free(c.null(c.Opaque))
        let digits = [21]u8 { '-', '9', '2', '2', '3', '3', '7', '2', '0', '3', '6', '8', '5', '4', '7', '7', '5', '8', '0', '8', 0 }
        let number: i64 = strtoll(c.cast(c.pointer_of(digits), c.Char), c.null(MutPtr(c.Char)), 10)
        assert_equal(number, -9223372036854775808)
        assert_equal(llabs(number + 1), 9223372036854775807)
        let minus = [3]u8 { '-', '1', 0 }
        assert_equal(strtoull(c.cast(c.pointer_of(minus), c.Char), c.null(MutPtr(c.Char)), 10), 18446744073709551615)
    }
    print(length(1) catch 99, length(2) catch 99)
}
'''


HANDLES = '''import "base:cleanup"

extern "C" fn malloc(size: usize) -> MutPtr(u8);
extern "C" fn free(memory: MutPtr(u8));

pub type Handle {
    private raw: MutPtr(u8),
    size: usize,
}

impl cleanup.Cleanup for Handle {
    fn cleanup(self: mut Handle) {
        print("free", self.size)
        unsafe { free(self.raw) }
    }
}

export fn open(size: usize) -> Handle {
    unsafe { return Handle { raw: malloc(size), size: size } }
}

export fn size_of(handle: ref Handle) -> usize { return handle.size }
'''
HANDLE_USER = '''import handles.{Handle, open, size_of}

fn keep(handle: Handle) { print("keep", size_of(handle)) }

fn main() {
    let a = open(8)
    let b = open(16)
    let c = open(24)
    keep(move a)
    print(size_of(b), size_of(c))
}
'''


@unittest.skipUnless(CLANG, 'Clang required for native C interop')
class CTypesTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def build(self, program, *options):
        (self.root / 'main.crk').write_text(program)
        return subprocess.run([sys.executable, ROOT / 'crank', 'build', '--target', 'native', *options,
                               '-o', self.root / 'out', self.root / 'main.crk'], capture_output=True, text=True, timeout=120)

    def check_headers(self, program, headers):
        # The Windows system headers are resolved by Clang through the SDK.
        # Use the same declaration and layout probe as --foreign-header.
        from crank_lang.backends.c.backend import CBackend
        from crank_lang.frontend.c_interop import foreign_prototype, run_foreign_header_probe
        from crank_lang.frontend.modules import compile_path
        source = self.root / 'main.crk'
        source.write_text(program)
        _, checker, diagnostics, _ = compile_path(source, target='native')
        self.assertFalse(diagnostics, diagnostics)
        emitter = CBackend(checker)
        emitter.generate()
        declarations = [foreign_prototype(fn, fn.attrs['c_symbol']) + ';'
                        for fn in emitter.foreign_functions.values()]
        run_foreign_header_probe(CLANG, declarations, emitter.c_records, headers, self.root)

    def run_both(self, program, *options, link=()):
        """The output of the program as Clang built it, and as GCC builds its module.c."""
        release = '--release' in options
        if WINDOWS:
            # The compiler does not ingest COFF objects. Give them directly
            # to the external linker alongside the emitted translation unit.
            self.check_headers(program, [options[i+1] for i, flag in enumerate(options) if flag == '--foreign-header'])
            options = ('--emit', 'c')
        built = self.build(program, *options)
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
        programs = [self.root / 'out' / host_target().program_name]
        if WINDOWS:
            subprocess.run([CLANG, '-std=c11', '-O2' if release else '-O0', self.root / 'out/module.c',
                            *link, *host_target().link_options(), '-o', programs[0]], check=True, timeout=120)
        elif GCC:
            programs.append(self.root / 'gcc-program')
            subprocess.run([GCC, '-std=c11', '-O2', '-ffp-contract=off', '-w', self.root / 'out/module.c', *link, '-lm',
                            '-o', programs[1]], check=True, capture_output=True, text=True, timeout=120)
        for path in programs:
            result = subprocess.run([path], capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            yield result.stdout

    def test_a_handle_with_a_cleanup_crosses_modules(self):
        # Only a private pointer of a type with a Cleanup may leave its module: it is freed once.
        (self.root / 'handles.crk').write_text(HANDLES)
        expected = 'keep 8\nfree 8\n16 24\nfree 24\nfree 16\n'
        for options in ((), ('--release',)):
            for said in self.run_both(HANDLE_USER, *options, '--link-library', 'c'): self.assertEqual(said, expected)
        if not WINDOWS:
            checked = self.root / 'checked'
            subprocess.run([CLANG, '-std=c11', '-g', '-w', '-fsanitize=address,undefined', '-fno-sanitize-recover=all',
                            self.root / 'out/module.c', '-lm', '-o', checked], check=True, capture_output=True, text=True, timeout=120)
            done = subprocess.run([checked], capture_output=True, text=True, timeout=30)
            self.assertEqual((done.returncode, done.stdout), (0, expected), done.stderr)

    def test_a_handle_stays_in_its_module(self):
        used = 'import "base:ptr"\nimport handles.{Handle, open, size_of}\nfn main() { %s }\n'
        start = HANDLES.index('impl cleanup'), HANDLES.index('export fn open')
        for library, body, code in ((HANDLES, 'let a = open(8) unsafe { let p = a.raw }', 'E206'),
                                    (HANDLES, 'let a = Handle { raw: ptr.null(u8), size: 1 }', 'E206'),
                                    (HANDLES, 'let Handle { raw, size } = open(8)', 'E206'),
                                    (HANDLES, 'let a = open(8) let b = a', 'E160'),
                                    (HANDLES.replace('private raw', 'raw'), 'let a = open(8)', 'E214'),
                                    (HANDLES[:start[0]] + HANDLES[start[1]:], 'let a = open(8)', 'E214')):
            with self.subTest(body=body, code=code):
                (self.root / 'handles.crk').write_text(library)
                (self.root / 'main.crk').write_text(used % body)
                done = subprocess.run([sys.executable, ROOT / 'crank', 'check', self.root / 'main.crk'], capture_output=True, text=True, timeout=120)
                self.assertEqual(done.returncode, 1)
                self.assertIn(f'error[{code}]', done.stderr + done.stdout)

    def test_edge_values_cross_in_both_directions(self):
        sides = [c_side(ty) for ty in SMALL]
        header = ['#include <stdint.h>', '#include <stddef.h>', 'struct Small { int8_t a; _Bool b, c; int8_t d; size_t e; };',
                  MIXED_C[0] + ';', SWAP_C[0] + ';', *(line for lines, _ in sides for line in lines)]
        (self.root / 'small.h').write_text('\n'.join(header) + '\n')
        (self.root / 'small.c').write_text('#include "small.h"\n' + '\n'.join(
            [*(line for _, lines in sides for line in lines), *(f'{head} {{ {body} }}' for head, body in (MIXED_C, SWAP_C))]) + '\n')
        imports, bodies = zip(*map(crank_side, SMALL))
        program = ('import "base:c"\n' + MIXED + '\n'.join(line for lines in imports for line in lines) + '\nfn main() {\nunsafe {\n'
                   + '\n'.join([MIXED_BODY, *(line for lines in bodies for line in lines)]) + '\n}\nprint("crossed")\n}\n')
        for compiler in COMPILERS:
            for level in ('-O0', '-O2'):
                for release in ((), ('--release',)):
                    with self.subTest(compiler=compiler, level=level, release=release):
                        subprocess.run([compiler, '-std=c11', level, *PIC, '-c', self.root / 'small.c', '-o', self.root / 'small.o'],
                                       check=True, capture_output=True, text=True)
                        outputs = list(self.run_both(program, *release, '--foreign-object', self.root / 'small.o',
                                                     '--foreign-header', self.root / 'small.h', link=[self.root / 'small.o']))
                        self.assertEqual(set(outputs), {'crossed\n'})

    def test_char_pointers_cross_in_every_place(self):
        (self.root / 'text.h').write_text('#include <stddef.h>\n' + TEXT_H)
        (self.root / 'text.c').write_text('#include "text.h"\n' + TEXT_C)
        subprocess.run([CLANG, *PIC, '-c', self.root / 'text.c', '-o', self.root / 'text.o'], check=True)
        outputs = self.run_both(TEXT, '--foreign-object', self.root / 'text.o', *(option for header in (
            self.root / 'text.h', self.libc_header('string.h'), self.libc_header('stdlib.h')) for option in ('--foreign-header', header)),
            link=[self.root / 'text.o'])
        self.assertEqual(set(outputs), {'3 99\n'})

    def test_long_long_is_only_a_parameter_or_result_of_an_import(self):
        for source in ('extern "C" type Wide { value: c.LongLong }\nfn main() {}', 'fn main() { let x: c.LongLong = 1 }',
                       'fn wide(x: c.LongLong) {}\nfn main() {}', 'extern "C" fn wide(x: c.LongLong) {}\nfn main() {}',
                       'extern "C" fn wide(x: Ptr(c.LongLong));\nfn main() {}', 'extern "C" fn wide(x: []c.LongLong);\nfn main() {}',
                       'extern "C" fn wide(x: CFn(fn(c.LongLong) -> i32));\nfn main() {}'):
            with self.subTest(source=source):
                built = self.build('import "base:c"\n' + source + '\n', '--link-library', 'c')
                self.assertEqual(built.returncode, 1, built.stderr)
                self.assertRegex(built.stderr, r'error\[E\d+\]: ')
                self.assertNotIn('@c.', built.stderr)

    def libc_header(self, name):
        if WINDOWS:
            header = self.root / ('sdk-' + name)
            header.write_text(f'#include <{name}>\n')
            return header
        prefix = macos_sdk() if sys.platform == 'darwin' else Path('/')
        return prefix / 'usr/include' / name

    def test_libc_functions_match_their_headers(self):
        outputs = self.run_both(LIBRARIES, '--link-library', 'c', '--foreign-header', self.libc_header('string.h'),
                                '--foreign-header', self.libc_header('stdlib.h'))
        self.assertEqual(set(outputs), {'5\n-32768 -2 3 4 32767\n'})
        if sys.platform == 'darwin':
            report = json.loads((self.root / 'out/module.native.json').read_text())
            stub = macos_sdk() / 'usr/lib/libSystem.tbd'
            self.assertEqual(report['link_libraries'][0]['path'], str(stub))
            self.assertTrue(all(str(stub) in command for command in report['commands']))

    @unittest.skipUnless(sys.platform == 'darwin' or ZLIB.is_file(), 'zlib.h required')
    def test_zlib_matches_its_header_and_is_in_the_report(self):
        source, header, option = CRC, ZLIB, '-lz'
        if sys.platform == 'darwin':
            # zlib's uLong matches size_t here. uint64_t is unsigned long long.
            source = CRC.replace('u64', 'usize')
            sdk = macos_sdk()
            header, option = sdk / 'usr/include/zlib.h', str(sdk / 'usr/lib/libz.tbd')
        outputs = self.run_both(source, '--link-library', 'z', '--foreign-header', header, link=['-lz'])
        self.assertEqual(set(outputs), {f'{0xCBF43926}\n'})
        report = json.loads((self.root / 'out/module.native.json').read_text())
        self.assertEqual([item['name'] for item in report['link_libraries']], ['z'])
        self.assertTrue(Path(report['link_libraries'][0]['resolved_path']).is_file())
        if sys.platform == 'darwin':
            self.assertEqual(report['link_libraries'][0]['path'], option)
        self.assertTrue(all(option in command for command in report['commands']))

    def test_a_byte_pointer_is_not_a_char_pointer(self):
        source = LIBRARIES.replace('Ptr(c.Char)', 'Ptr(u8)').replace('c.cast(c.pointer_of(text), c.Char)', 'c.pointer_of(text)')
        if WINDOWS:
            with self.assertRaisesRegex(ValueError, 'E213') as error:
                self.check_headers(source, [self.libc_header('string.h')])
            self.assertIn('strlen is declared with a different signature in the header', str(error.exception))
            return
        built = self.build(source, '--link-library', 'c', '--foreign-header', self.libc_header('string.h'))
        self.assertIn('E213', built.stderr)
        self.assertIn('strlen is declared with a different signature in the header', built.stderr)

    def test_a_bad_library_name_builds_nothing(self):
        for name, message in (('no-such-crank-library', 'the linker finds no lib'), ('../z', 'takes a name'), ('Wl,-x', 'takes a name')):
            with self.subTest(name=name):
                built = self.build(CRC, '--link-library', name)
                self.assertEqual(built.returncode, 1)
                self.assertIn(message, built.stderr)
                self.assertFalse((self.root / 'out').exists())
        built = self.build(CRC)
        self.assertIn('--link-library', built.stderr)

    def test_adding_native_code_needs_extern(self):
        # Each runs code as it loads, so the program need not call it.
        loads = '__attribute__((constructor)) static void load(void) {}\n'
        (self.root / 'load.c').write_text(loads)
        subprocess.run([CLANG, *PIC, '-c', self.root / 'load.c', '-o', self.root / 'load.o'], check=True)
        subprocess.run(['llvm-ar' if WINDOWS else 'ar', 'rcs', self.root / 'load.a', self.root / 'load.o'], check=True)
        for option, value in (('--link-library', 'c'), ('--foreign-object', self.root / 'load.o'), ('--foreign-object', self.root / 'load.a')):
            for limits, accepted in (('[]', False), ('["extern"]', True)):
                (self.root / 'crank.toml').write_text(f'[permissions]\nproject = {limits}\n')
                with self.subTest(option=option, value=value, limits=limits):
                    built = self.build('fn main() {}\n', option, value)
                    if WINDOWS and accepted and option == '--link-library':
                        # The permission check succeeds before target rejection.
                        self.assertEqual(built.returncode, 1, built.stderr)
                        self.assertIn('the linker finds no libc', built.stderr)
                    else:
                        self.assertEqual(built.returncode, 0 if accepted else 1, built.stderr)
                    self.assertEqual(f'E410]: {option} {value} uses extern' in built.stderr, not accepted, built.stderr)
        (self.root / 'crank.toml').write_text('[permissions]\nproject = []\n')
        built = self.build('fn main() {}\n', '--release', '--native-lto', 'thin', '--foreign-bitcode', self.root / 'absent.bc')
        self.assertIn('E410', built.stderr)


if __name__ == '__main__':
    unittest.main()
