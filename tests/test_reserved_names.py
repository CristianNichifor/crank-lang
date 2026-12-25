"""Declarations under a name of the compiler: one error for a reserved name, and no clash with the compiler's own types."""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crank_lang.frontend.frontend import Fault, compile_source  # noqa: E402
from crank_lang.frontend.modules import compile_path  # noqa: E402
from crank_lang.ir.ir import lower  # noqa: E402

ENUM = '''enum NAME { None, Int(u32), Pair { a: u32, b: u32 } }
type Node { kind: NAME, all: [2]NAME }
fn make(n: u32) -> NAME { if n == 0 { return NAME.None } if n == 1 { return NAME.Pair { a: 1, b: 2 } } return NAME.Int(n) }
fn read(t: ref NAME) -> u32 { match t { NAME.None { return 0 } NAME.Int(n) { return n } NAME.Pair { a, b } { return a + b } } }
fn same(comptime T: Type, x: T) -> T { return x }
fn go(f: ref fn(NAME) -> u32) -> u32 { let n = Node { kind: make(2), all: [2]NAME { NAME.None, NAME.None } } return f(n.kind) + read(n.all[0]) + same(u32, 1) }
'''
RECORD = '''type NAME { a: u32, b: u32 }
trait Size { fn size(self: ref Self) -> u32 }
impl Size for NAME { fn size(self: ref NAME) -> u32 { return self.a } }
fn make(n: u32) -> NAME { return NAME { a: n, b: n } }
fn bytes(data: []u8) -> usize { return data.len + make(1).a as usize }
'''
FUNCTION = '''type Row { a: u32 }
fn NAME(r: ref Row, k: u32, l: bool, m: bool, o: bool) -> u32 { if k == 0 { return r.a } return NAME(r, k - 1, l, m, o) }
fn go(r: ref Row) -> u32 { return NAME(r, 4, true, true, false) }
'''
ERROR = '''error NAME { Bad, Worse { n: u32 } }
fn go(n: u32) -> NAME!u32 { if n == 1 { fail NAME.Bad } if n == 2 { fail NAME.Worse { n } } return n }
fn twice() -> NAME!u32 { return 1 + try go(2) }
'''


class ReservedNameTests(unittest.TestCase):
    def codes(self, source):
        _, _, _, found = compile_source(source)
        return [(d.code, d.message) for d in found]

    def test_a_reserved_name_is_one_error(self):
        for shape, names in ((ENUM, ('Type', 'Allocator')), (RECORD, ('Type', 'Arena', 'ByteBuilder')),
                             (FUNCTION, ('view', 'clone', 'print', 'buffer')), (ERROR, ('Type', 'IO'))):
            for name in names:
                with self.subTest(name=name, shape=shape[:12]):
                    self.assertEqual(self.codes(shape.replace('NAME', name) + 'fn main() {}\n'), [('E104', f'Reserved declaration name {name}')])

    def test_other_mistakes_stay(self):
        found = self.codes(ENUM.replace('NAME', 'Type') + 'fn wrong(t: Type) -> u32 { return t }\nfn main() { print(missing) }\n')
        self.assertEqual(found, [('E104', 'Reserved declaration name Type'), ('E103', 'Expected u32, found Type'), ('E101', "Unknown name 'missing'")])

    def test_an_escaping_closure_does_not_hide_it(self):
        found = self.codes('import "base:mem"\ntype Type { n: i32 }\nfn go(f: own fn(i32) -> i32, t: Type) -> i32 { return f(t.n) }\nfn main() {}\n')
        self.assertEqual(found, [('E104', 'Reserved declaration name Type')])

    def test_a_module_may_declare_the_words_of_the_compiler(self):
        library = '''error Bad { Oops }
type Row { a: u32 }
fn part(data: []u8, n: usize) -> []u8 { return data[0..n] }
fn sum(data: [3]u8) -> Bad!u8 { if data[0] == 9 { fail Bad.Oops } return data[0] + data[1] }
fn held(r: ref Row) -> ref u32 { return ref r.a }
fn call(f: ref fn(u32) -> u32, n: u32) -> u32 { return f(n) }
fn size(data: ref Buffer(u8)) -> usize { return data.len }
pub fn total() -> u32 {
    let data = [3]u8 { 1, 2, 3 }
    mut heap = system_allocator()
    let own = buffer.fill(mut heap, 4, 1 as u8) catch return 0
    return part(view(data), 2).len as u32 + (sum(data) catch 0) as u32 + held(Row { a: 5 }) + call(fn(n: u32) -> u32 { return n }, 6) + size(own) as u32
}
'''
        declarations = ('pub fn NAME(data: []u8) -> usize { return data[0..].len }', 'pub type NAME { n: usize }', 'pub enum NAME { A, B }')
        with tempfile.TemporaryDirectory() as folder:
            entry = Path(folder) / 'main.crk'
            for name in ('slice', 'array', 'ref', 'fn'):
                for declaration in declarations:
                    if name in {'ref', 'fn'} and declaration.startswith('pub fn'): continue
                    with self.subTest(name=name, declaration=declaration[:8]):
                        (Path(folder) / 'library.crk').write_text(library.replace('held(Row { a: 5 })', '5') + declaration.replace('NAME', name) + '\n')
                        entry.write_text('import library.{total}\nfn main() { print(total()) }\n')
                        _, checker, found, _ = compile_path(entry)
                        self.assertEqual([d.message for d in found], [])
                        lower(checker)
            # The importing module writes []u8 beside the imported name as well.
            entry.write_text('import library.{slice}\nfn size(data: []u8) -> usize { return slice(data) + data[0..1].len }\nfn main() { print(size("ab")) }\n'
                             .replace('size("ab")', 'size(view("ab"))'))
            (Path(folder) / 'library.crk').write_text(declarations[0].replace('NAME', 'slice') + '\n')
            _, checker, found, _ = compile_path(entry)
            self.assertEqual([d.message for d in found], [])
            lower(checker)


if __name__ == '__main__':
    unittest.main()
