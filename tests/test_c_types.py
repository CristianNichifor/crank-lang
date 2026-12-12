"""Every C scalar and char pointer in both directions, checked against the C header."""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from crank_lang.frontend.c_interop import C_SCALAR_TYPES
from crank_lang.integer_types import INTEGER_TYPES

ROOT = Path(__file__).resolve().parents[1]
CLANG, GCC = shutil.which('clang'), shutil.which('gcc')
COMPILERS = [compiler for compiler in (CLANG, GCC) if compiler]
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


# A char pointer in every place a pointer can be: argument, result, local, null and record field.
TEXT_H = 'struct Named { const char *name; size_t size; };\nstruct Named named(void);\nchar *find(const char *name);\n'
TEXT_C = ('struct Named named(void) { return (struct Named){ "crank", 5 }; }\n'
          'char *find(const char *name) { static char text[] = "\\377ok"; return name[0] == 1 ? text : 0; }\n')
TEXT = '''import "base:c"

extern "C" type Named { name: Ptr(c.Char), size: usize }
extern "C" fn named() -> Named;
extern "C" fn find(name: Ptr(c.Char)) -> NullableMutPtr(c.Char);
extern "C" fn strlen(text: Ptr(c.Char)) -> usize;
extern "C" fn free(memory: NullableMutPtr(c.Opaque));

fn length(key: u8) -> !usize {
    let name = [1]u8 { key }
    unsafe {
        let text = try c.non_null(find(c.cast(c.pointer_of(name), c.Char)))
        let bytes = c.slice_from(c.cast(text, u8), strlen(text) as u64)
        assert_eq(bytes[0], 255)
        return bytes.len
    }
}

fn main() {
    unsafe {
        let found = named()
        assert_eq(strlen(found.name), found.size)
        free(c.null(c.Opaque))
    }
    print(length(1) catch 99, length(2) catch 99)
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

    def run_both(self, program, *options, link=()):
        """The output of the program as Clang built it, and as GCC builds its module.c."""
        built = self.build(program, *options)
        self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
        programs = [self.root / 'out/program']
        if GCC:
            programs.append(self.root / 'gcc-program')
            subprocess.run([GCC, '-std=c11', '-O2', '-ffp-contract=off', '-w', self.root / 'out/module.c', *link, '-lm',
                            '-o', programs[1]], check=True, capture_output=True, text=True, timeout=120)
        for path in programs:
            result = subprocess.run([path], capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            yield result.stdout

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
                        subprocess.run([compiler, '-std=c11', level, '-fPIC', '-c', self.root / 'small.c', '-o', self.root / 'small.o'],
                                       check=True, capture_output=True, text=True)
                        outputs = list(self.run_both(program, *release, '--foreign-object', self.root / 'small.o',
                                                     '--foreign-header', self.root / 'small.h', link=[self.root / 'small.o']))
                        self.assertEqual(set(outputs), {'crossed\n'})

    def test_char_pointers_cross_in_every_place(self):
        (self.root / 'text.h').write_text('#include <stddef.h>\n' + TEXT_H)
        (self.root / 'text.c').write_text('#include "text.h"\n' + TEXT_C)
        subprocess.run([CLANG, '-fPIC', '-c', self.root / 'text.c', '-o', self.root / 'text.o'], check=True)
        outputs = self.run_both(TEXT, '--foreign-object', self.root / 'text.o', *(option for header in (
            self.root / 'text.h', '/usr/include/string.h', '/usr/include/stdlib.h') for option in ('--foreign-header', header)),
            link=[self.root / 'text.o'])
        self.assertEqual(set(outputs), {'3 99\n'})


if __name__ == '__main__':
    unittest.main()
