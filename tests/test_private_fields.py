"""Module-private record fields (E206) and closure of forged flattened names."""
import tempfile
import unittest
from pathlib import Path

from tools.checks.conformance import checked
from crank_lang.frontend.frontend import Fault, compile_source

LIB = """module lib
import "base:mem"
pub error Error { include mem.Error }
pub enum Kind { Open, Frozen(i32) }
pub type Account { owner: i32, private balance: i32, private history: Buffer(u8), private kind: Kind }
pub type Plain { value: i32 }
fn secret() -> i32 { return 42 }
type Hidden { x: i32 }
export fn open(owner: i32) -> Error!Account {
    mut heap = system_allocator()
    return Account {owner: owner, balance: 1, history: try buffer(u8, mut heap, 1), kind: Kind.Open}
}
export fn reveal() -> i32 { return secret() }
"""

PREFIX = "import lib.{Account,Kind,Plain,open,reveal,Error}\nfn bump(v: mut i32) {}\nfn peek(v: u8) {}\nfn look(v: []u8) {}\n"


class PrivateFieldTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / 'lib.crk').write_text(LIB)

    def compile(self, main, extra=None):
        for name, source in (extra or {}).items():
            (self.root / name).write_text(source)
        path = self.root / 'main.crk'
        path.write_text(main)
        return checked(path)

    def rejected(self, main, codes=('E206',), extra=None):
        with self.assertRaises(Fault, msg=main) as caught:
            self.compile(main, extra)
        self.assertIn(caught.exception.diagnostic.code, codes, caught.exception.diagnostic.message)

    def body(self, statements):
        return PREFIX + ("fn main() -> Error!void {\n    mut a = try open(1)\n    mut b = try open(2)\n"
                         f"    {statements}\n    return\n}}\n")

    def test_every_external_access_path_is_rejected(self):
        for statement in [
            'print(a.balance)', 'a.balance = 3', 'a.balance += 1', 'peek(a.history[0])',
            'print(a.history.len)', 'look(a.history[0..1])', 'look(view(a.history))',
            'bump(mut a.balance)', 'for v in a.history { peek(v) }',
            'match borrow a.kind { Kind.Open {} Kind.Frozen(_) {} }',
            'print(buffer_capacity(a.history))', 'try buffer_push(mut a.history, 1)',
            'defer print(a.balance)', 'let h = a.history',
            'mut heap = system_allocator() mut rows = try buffer_reserve(Account, mut heap, 1) try buffer_push(mut rows, move b) bump(mut rows[0].balance)',
        ]:
            with self.subTest(statement=statement):
                self.rejected(self.body(statement))

    def test_constructor_literals_are_controlled(self):
        self.rejected(PREFIX + 'fn main() -> Error!void { mut heap = system_allocator() let a = Account {owner: 1, balance: 2, '
                      'history: try buffer(u8, mut heap, 0), kind: Kind.Open} return }\n')
        # A record of only public fields keeps its literal.
        self.compile(PREFIX + 'fn main() { let p = Plain {value: 1} print(p.value) }\n')

    def test_external_structural_equality_and_print_of_private_graphs(self):
        wrap = 'type Wrap { a: Account, n: i32 }\n'
        for statement in ['assert(a == b)', 'assert_equal(a, b)', 'print(a)',
                          'let w = Wrap {a: move a, n: 1} let v = Wrap {a: move b, n: 1} assert(w == v)',
                          'let w = Wrap {a: move a, n: 1} print(w)']:
            with self.subTest(statement=statement):
                main = self.body(statement).replace(PREFIX, PREFIX + wrap)
                self.rejected(main, ('E206', 'E122', 'E193'))

    def test_external_templates_and_specializations_gain_no_access(self):
        self.rejected(PREFIX + 'fn get(comptime T: Type, a: mut Account, x: T) -> i32 { return a.balance }\n'
                      'fn main() -> Error!void { mut a = try open(1) print(get(u8, mut a, 1)) return }\n')
        # A diamond of importers: neither intermediate module gains access.
        mid = 'module {0}\nimport lib.{{Account,open}}\nexport fn {0}_peek(a: mut Account) -> i32 {{ return a.balance }}\n'
        self.rejected('import left.{left_peek}\nimport right.{right_peek}\nfn main() {}\n',
                      extra={'left.crk': mid.format('left'), 'right.crk': mid.format('right')})

    def test_whole_value_ownership_is_unrestricted(self):
        self.compile(PREFIX + 'type Wrap { a: Account }\n'
                     'fn pass(a: Account) -> Account { return move a }\n'
                     'fn main() -> Error!void { let a = try open(1) let w = Wrap {a: pass(move a)} '
                     'mut heap = system_allocator() mut rows = try buffer_reserve(Wrap, mut heap, 1) try buffer_push(mut rows, move w) '
                     'print(reveal()) return }\n')

    def test_forged_flattened_names_are_rejected(self):
        for main in ['import lib.{reveal}\nfn main() { print(m1__secret()) }\n',
                     'import lib.{reveal}\nfn f(h: m1__Hidden) -> i32 { return 1 }\nfn main() {}\n',
                     'import lib.{reveal}\nfn main() { print(m0__secret()) }\n']:
            with self.subTest(main=main):
                self.rejected(main, ('E207',))

    def test_imported_modules_cannot_name_entry_module_declarations(self):
        main = ('import back.{probe}\nfn entry_secret() -> i32 { return 7 }\ntype EntryHidden { x: i32 }\n'
                'enum EntryKind { A, B }\ncontext EntryCtx { n: i32 }\nfn main() { print(probe()) }\n')
        # Each body exercises a separate resolution path: call, literal, signature
        # type, type operand, enum arm and capability.
        for body in ['export extern "C" fn probe() -> i32 { return entry_secret() }\n',
                     'export extern "C" fn probe() -> i32 { let p = EntryHidden {x: 5} return p.x }\n',
                     'fn take(h: EntryHidden) -> i32 { return 1 }\nexport extern "C" fn probe() -> i32 { return 1 }\n',
                     'export extern "C" fn probe() -> i32 { mut heap = system_allocator() let r = buffer_reserve(EntryHidden, mut heap, 0) catch return 0 return 1 }\n',
                     'fn arm(k: EntryKind) -> i32 { match k { EntryKind.A { return 1 } EntryKind.B { return 2 } } }\nexport extern "C" fn probe() -> i32 { return 1 }\n',
                     'fn ctx() -> i32 using EntryCtx { return context.n }\nexport extern "C" fn probe() -> i32 { return 1 }\n']:
            with self.subTest(body=body):
                self.rejected(main, ('E101', 'E102', 'E130'), extra={'back.crk': 'module back\n' + body})

    def test_contextual_marker_keeps_private_an_ordinary_name(self):
        self.compile('type Legacy { private: i32 }\nfn private(v: Legacy) -> i32 { return v.private }\n'
                     'fn main() { print(private(Legacy {private: 2})) }\n')
        self.compile('fn main() { let private = 3 print(private) }\n')

    def test_deep_and_cyclic_private_graphs_fail_safely(self):
        chain = 'pub type P0 { private v: i32 }\n' + ''.join(
            f'pub type P{k} {{ private inner: P{k - 1} }}\n' for k in range(1, 400))
        literal = 'P0 {v: 1}'
        for k in range(1, 400):
            literal = f'P{k} {{inner: {literal}}}'
        lib = 'module deep\n' + chain + f'export fn make() -> P399 {{ return {literal} }}\n'
        main = 'import deep.{P399,make}\nfn main() { let a = make() let b = make() assert(a == b) }\n'
        try:
            self.rejected(main, ('E206', 'E003', 'E121', 'E183'), extra={'deep.crk': lib})
        except RecursionError:
            self.fail('deep private graph raised a host RecursionError')
        cyclic = 'module cyc\npub type A { private b: B }\npub type B { private a: A }\n'
        self.rejected('import cyc.{A}\nfn main() {}\n', ('E121',), extra={'cyc.crk': cyclic})


if __name__ == '__main__':
    unittest.main()
