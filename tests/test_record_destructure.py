"""Consuming record destructuring (docs/reference/operational-contract.md section 11)."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tools.checks.conformance import checked
from crank_lang.frontend.frontend import Fault
from crank_lang.interpreter.runtime import Interpreter

ROOT = Path(__file__).resolve().parents[1]

PRELUDE = """import "base:mem"
error Error { include mem.Error, Stop = "stop" }
type Pair { a: i32, b: i32 }
type Row { cells: Buffer(u8), id: i32, tags: Buffer(u8) }
type Box(comptime T: Type) { item: T, n: i32 }
fn row(id: i32) -> Error!Row { mut heap = system_allocator() return Row {cells: try buffer(u8, mut heap, 1), id: id, tags: try buffer(u8, mut heap, 2)} }
"""


class RecordDestructureTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def compile(self, main, extra=None):
        for name, source in (extra or {}).items():
            (self.root / name).write_text(source)
        path = self.root / 'main.crk'
        path.write_text(main)
        return checked(path)

    def rejected(self, main, codes, extra=None):
        with self.assertRaises(Fault, msg=main) as caught:
            self.compile(main, extra)
        self.assertIn(caught.exception.diagnostic.code, codes, caught.exception.diagnostic.message)

    def run_main(self, main):
        lines = []
        vm = Interpreter(self.compile(main), lines.append)
        vm.run('main')
        return lines, vm.live

    def test_excluded_pattern_forms(self):
        # A trailing comma matches record literals and is accepted. `_` stays a plain
        # let name but is excluded as a destructuring binding.
        self.compile(PRELUDE + 'fn main() { let _ = 1 let Pair {a: x, b: y,} = Pair {a: 1, b: 2} print(x + y + _) }\n')
        for body in ['let Pair {a: _, b: y} = Pair {a: 1, b: 2} print(y)',
                     'let Pair {b: y, a: _} = Pair {a: 1, b: 2} print(y)',
                     'let Pair {..} = Pair {a: 1, b: 2}',
                     'let Pair {a: x, ..} = Pair {a: 1, b: 2} print(x)',
                     'let {a: x, b: y} = Pair {a: 1, b: 2} print(x)']:
            with self.subTest(body=body):
                self.rejected(PRELUDE + f'fn main() {{ {body} }}\n', ('E002', 'E103', 'E107'))

    def test_bare_template_and_type_parameter_patterns_are_rejected(self):
        self.rejected(PRELUDE + 'fn main() { let Box {item: v, n: c} = Box(i32) {item: 1, n: 2} print(v) }\n',
                      ('E103', 'E130'))
        self.rejected(PRELUDE + 'fn main() { let Box(u8) {item: v, n: c} = Box(i32) {item: 1, n: 2} print(v) }\n',
                      ('E103',))
        self.rejected(PRELUDE + 'fn open(comptime T: Type, v: T) -> i32 { let T {n: c} = move v return c }\n'
                      'fn main() {}\n', ('E002', 'E102', 'E103', 'E107', 'E130'))

    def test_source_is_evaluated_once_and_copyable_source_stays_live(self):
        lines, live = self.run_main(PRELUDE + """
fn bump(calls: mut i32) -> Pair {
    calls += 1
    return Pair {a: calls, b: 10}
}
fn main() {
    mut calls = 0
    let Pair {b: y, a: x} = bump(mut calls)
    mut p = Pair {a: 3, b: 4}
    let Pair {a: pa, b: pb} = p
    p.a = 9
    let Pair {b: mb, a: ma} = move p
    p.b = 5
    print(calls) print(x + y) print(pa + pb) print(ma + mb) print(p.a + p.b)
}
""")
        self.assertEqual((lines, live), (['1', '11', '7', '13', '14'], 0))

    def test_unused_owners_drop_at_the_destructuring_statement(self):
        lines, live = self.run_main(PRELUDE + """
fn main() -> Error!void {
    let Row {tags: t, id: n, cells: c} = try row(1)
    print(live_allocations())
    let Row {id: m, cells: d, tags: u} = try row(2)
    print(live_allocations())
    print(d.len)
    print(live_allocations())
    print(n + m)
    return
}
""")
        self.assertEqual((lines, live), (['0', '1', '1', '0', '3'], 0))

    def test_exits_after_destructuring_release_every_owner(self):
        lines, live = self.run_main(PRELUDE + """
fn work(mode: i32) -> Error!i32 {
    defer print("exit")
    let Row {cells: c, id: n, tags: t} = try row(mode)
    if mode == 0 { fail Error.Stop }
    if mode == 1 { return n }
    mut k = 0
    mut total = 0
    while k < 3 {
        let Row {tags: tt, cells: cc, id: kk} = try row(k)
        k += 1
        if kk == 0 { continue }
        if kk == 2 { break }
        total += (cc.len + tt.len + t.len) as i32
    }
    return total + (c.len as i32)
}
fn main() {
    print(work(0) catch -1)
    print(work(1) catch -1)
    print(work(2) catch -1)
    print(live_allocations())
}
""")
        self.assertEqual((lines, live), (['exit', '-1', 'exit', '1', 'exit', '6', '0'], 0))

    def test_lowered_form_is_one_atomic_operation_in_declaration_order(self):
        ir = self.compile(PRELUDE + """fn main() -> Error!void {
    let Row {tags: t, id: n, cells: c} = try row(1)
    print(n)
    return
}
""")
        body = next(f for name, f in ir.functions.items() if 'main' in name).children
        kinds = [(s.kind, s.value) for s in body]
        # One operation, no separate field moves; unused owners then drop at
        # once in reverse declaration order, exactly like the whole record.
        self.assertEqual(kinds[:3], [('destructure', 'Row'), ('drop', 't'), ('drop', 'c')])
        node = body[0]
        self.assertEqual([(b.value, b.attrs['field']) for b in node.attrs['bindings']],
                         [('c', 'cells'), ('n', 'id'), ('t', 'tags')])
        self.assertTrue(node.attrs['owning'])
        self.assertEqual(sum(1 for s in body if s.kind in {'destructure', 'bind'}), 1)

    def test_privacy_outside_and_inside_the_defining_module(self):
        lib = """module lib
pub type Secret { private key: i32, shown: i32 }
pub type Open { shown: i32 }
export fn make() -> Secret { return Secret {key: 1, shown: 2} }
export fn reveal(s: Secret) -> i32 { let Secret {shown: v, key: k} = move s return k + v }
export fn peek(comptime T: Type, s: Secret, extra: T) -> i32 { let Secret {key: k, shown: v} = move s return k }
"""
        self.rejected('import lib.{Secret,make}\nfn main() { let Secret {key: k, shown: v} = make() print(k) }\n',
                      ('E206',), {'lib.crk': lib})
        # Naming only the public field is still an exactness error, never a bypass.
        self.rejected('import lib.{Secret,make}\nfn main() { let Secret {shown: v} = make() print(v) }\n',
                      ('E103', 'E206'), {'lib.crk': lib})
        ir = self.compile('import lib.{Secret,Open,make,reveal,peek}\n'
                          'fn main() { let Open {shown: v} = Open {shown: 3} '
                          'print(reveal(make()) + peek(u8, make(), 1) + v) }\n', {'lib.crk': lib})
        lines = []
        vm = Interpreter(ir, lines.append)
        vm.run('main')
        self.assertEqual(lines, ['7'])

    def test_qualified_record_and_variant_patterns(self):
        # namespace.Type {..} destructures like a bare record pattern; match arms
        # name namespace.Enum.Variant, with or without a payload binding.
        ir = self.compile('import "core:bytes"\nimport "core:config"\n'
                          'fn kind(k: config.DiagnosticKind) -> i32 { match k {\n'
                          '    config.DiagnosticKind.InvalidUtf8 { return 1 }\n'
                          '    config.DiagnosticKind.Syntax { return 2 }\n'
                          '    config.DiagnosticKind.InvalidEscape { return 3 }\n'
                          '    config.DiagnosticKind.DuplicateKey { return 4 } } return 0 }\n'
                          'fn main() {\n'
                          '    let data = [3]u8 {49, 10, 65}\n'
                          '    let bytes.Statistics {bytes: n, lines: l, digits: d, checksum: c} = bytes.inspect(data)\n'
                          '    let diag = config.Diagnostic {kind: config.DiagnosticKind.Syntax, start: 1, end: 4}\n'
                          '    let config.Diagnostic {kind: k, start: a, end: b} = diag\n'
                          '    print(n + d)\n'
                          '    print(kind(k))\n'
                          '    print(b - a)\n'
                          '}\n')
        lines = []
        vm = Interpreter(ir, lines.append)
        vm.run('main')
        self.assertEqual((lines, vm.live), (['4', '2', '3'], 0))

    def test_qualified_pattern_keeps_privacy(self):
        self.rejected('import "core:text"\n'
                      'error Error { include text.Error }\nfn main() -> Error!void { mut heap = system_allocator() let s = [1]u8 {65} let t = try text.from_slice(mut heap, s) '
                      'let text.Text {bytes: raw} = move t print(raw.len) return }\n', ('E206',))
        self.rejected('import "core:bytes"\nfn main() { let data = [0]u8 {} '
                      'let bytes.Missing {bytes: n} = bytes.inspect(data) print(n) }\n', ('E204',))

    def test_examples_exact_output(self):
        for path, out in (('tests/pass/record-destructure.crk', b'22\n'),
                          ('examples/record-destructure.crk', None)):
            run = subprocess.run([sys.executable, ROOT / 'crank', 'run', ROOT / path],
                                 capture_output=True, timeout=60)
            self.assertEqual(run.returncode, 0, run.stderr.decode())
            if out is not None:
                self.assertEqual(run.stdout.splitlines()[0] + b'\n', out)


if __name__ == '__main__':
    unittest.main()
