"""Scoped alias lifetime, origin and access checks independent of either emitter."""
import copy
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import build
from crank_lang.frontend.frontend import Fault, Ty, compile_source
from crank_lang.ir.ir import lower
from crank_lang.frontend.modules import compile_path
from crank_lang.interpreter.runtime import Buffer, Cell, EnumValue, Interpreter
import test_direct_wasm as scalar


FIXTURES = Path(__file__).parent / 'pass'
WORD = 'enum E { V([2]u8) } '
ROWS = 'import "base:mem"\nerror Error { include mem.Error }\ntype Row { id: i32, bytes: Buffer(u8) } '
FORWARD = 'fn forward(x: []u8) -> []u8 { return x } '
VISIT = 'fn visit(e: E, scratch: mut []u8) { match borrow e { E.V(bytes) { '
DESCRIPTOR = 'fn visit(a: mut [1]E, s: mut []E, flag: bool) { '
MODIFY = 's[0] = E.V([2]u8 {8,9})'
READ = 'assert_equal(bytes.len, 2)'
MATCH = 'match borrow a[0] { E.V(bytes) { '


class BorrowedAccessTests(unittest.TestCase):
    checked = scalar.DirectWasmTests.checked
    execute = scalar.DirectWasmTests.execute
    direct = scalar.DirectWasmTests.direct
    generate = scalar.DirectWasmTests.generate

    def rejected(self, source, *codes):
        _, _, checker, diagnostics = compile_source(source)
        if diagnostics:
            diagnostic = diagnostics[0]
        else:
            with self.assertRaises(Fault, msg=source) as failure:
                lower(checker)
            diagnostic = failure.exception.diagnostic
        self.assertIn(diagnostic.code, codes, diagnostic.message)

    def test_scoped_cleanup_and_index_capture_on_reused_instances(self):
        for file in ('exits', 'origins', 'lifetimes'):
            with self.subTest(file=file):
                _, checker, diagnostics, _ = compile_path(FIXTURES / f'borrowed-access-{file}.crk')
                self.assertEqual(diagnostics, [])
                ir = lower(checker)
                vm = Interpreter(ir)
                for _ in range(3):
                    for test in ir.tests:
                        vm.test(test)
                        self.assertEqual(vm.live, 0)
                calls = [(f'__test_{i}', []) for i in range(len(ir.tests))] * 3
                expected = [{'value': None}] * len(calls)
                self.assertEqual(self.direct(checker, calls), expected)
                if scalar.CLANG:
                    with tempfile.TemporaryDirectory() as temp:
                        build(ir, temp, target='wasm')
                        self.assertEqual(self.execute(Path(temp), calls), expected)

    def test_resource_profiles_for_pure_and_owning_visitors(self):
        from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
        from crank_lang.backends.shared.resource_profile import verify_freestanding_wasm, verify_wasm_memory

        for backend in ('direct', 'clang'):
            if backend == 'clang' and not scalar.CLANG:
                continue
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as temp:
                directory = Path(temp)
                compile_wasm = build_direct if backend == 'direct' else build
                options = {} if backend == 'direct' else {'target': 'wasm'}
                pure = self.checked((FIXTURES / 'borrowed-access-origins.crk').read_text())
                compile_wasm(pure, directory, profile='freestanding', wasm_memory_pages=2, **options)
                binary = (directory / 'module.wasm').read_bytes()
                self.assertEqual(verify_freestanding_wasm(binary), {'imports': 0, 'memory_grow': 0})
                self.assertEqual(verify_wasm_memory(binary, 2)['max_pages'], 2)
                self.assertEqual(self.execute(directory, [('__test_0', []), ('__test_1', [])]),
                                 [{'value': None}] * 2)
                owner = self.checked((FIXTURES / 'borrowed-access-exits.crk').read_text())
                with self.assertRaises(Fault) as caught:
                    compile_wasm(owner, directory, profile='freestanding', **options)
                self.assertEqual(caught.exception.diagnostic.code, 'P001')
                compile_wasm(owner, directory, wasm_memory_pages=2, **options)
                self.assertEqual(self.execute(directory, [('__test_0', [])] * 2), [{'value': None}] * 2)

    def test_visitor_parser_fails_cleanly_after_committing_a_row(self):
        example = (scalar.ROOT / 'examples/borrowed-visitor.crk').read_text()
        checker = self.checked(example + """
            fn counted(input:[]u8) -> Error!i32 {
                let batch = try parse(input)
                return consume(move batch) as i32
            }
            fn problem(cause:Error) -> Error!i32 { fail cause }
            test "visitor parser rolls back truncated rows and reports the failing field" {
                assert_equal(counted([0]u8 {}), 0)
                assert_equal(counted([3]u8 {1,1,7}), 1)
                assert_equal(counted([4]u8 {1,1,7,9}), problem(Error.TruncatedRowHeader))
                assert_equal(live_allocations(), 0)
                assert_equal(counted([6]u8 {1,1,7,9,2,6}), problem(Error.TruncatedRowPayload))
                assert_equal(live_allocations(), 0)
                let large = [513]u8 {LARGE_BYTES}
                assert_equal(counted(large), problem(Error.BatchIsTooLarge))
                assert_equal(large.len, 513)
            }
        """.replace('LARGE_BYTES', ','.join(['0'] * 513)))
        ir = lower(checker)
        vm = Interpreter(ir)
        for _ in range(2):
            vm.test(ir.tests[-1])
            self.assertEqual(vm.live, 0)
        name = f'__test_{len(ir.tests) - 1}'
        calls = [(name, [])] * 2
        expected = [{'value': None}] * len(calls)
        self.assertEqual(self.direct(checker, calls), expected)
        if scalar.CLANG:
            with tempfile.TemporaryDirectory() as temp:
                build(ir, temp, target='both')
                self.assertEqual(self.execute(Path(temp), calls), expected)
                proc = subprocess.run([sys.executable, scalar.ROOT / 'crank', 'call', temp, name],
                                      capture_output=True, timeout=15)
                self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_interpreter_borrows_existing_element_and_payload_storage(self):
        ir = lower(self.checked(ROWS + '''
            enum E { Rows(Buffer(Row)) }
            fn visit(e: mut E) -> i32 {
                mut total = 0
                match borrow e {
                    E.Rows(rows) { for row in rows { total += row.bytes[0] as i32 } }
                }
                return total
            }
        '''))
        data = Buffer([17], bound=True)
        row = {'id': 42, 'bytes': data}
        rows = Buffer([row, None], bound=True, element_type=Ty('Row'), initialized=1)
        owner = EnumValue(1, rows)
        backing = [owner, rows, row, data]
        deepcopy = copy.deepcopy

        def check_copy(value, *args):
            self.assertFalse(any(value is obj for obj in backing), 'borrow copied source storage')
            return deepcopy(value, *args)

        vm = Interpreter(ir)
        vm.live = 2
        with patch('crank_lang.interpreter.runtime.copy.deepcopy', side_effect=check_copy):
            for _ in range(3):
                self.assertEqual(vm.invoke(ir.functions['visit'], {'e': Cell(owner)}), 17)
                self.assertEqual((vm.live, owner.tag, rows.initialized), (2, 1, 1))
                self.assertIs(owner.value, rows)
                self.assertIs(rows[0], row)
                self.assertIs(row['bytes'], data)
                self.assertFalse(data.released)

    def test_aggregate_access_requires_scoped_projection(self):
        for statement, code in [
            ('let leaked = row', 'E122'), ('take(row)', 'E122'),
            ('take(move row)', 'E160'), ('let a = row.bytes', 'E122'),
            ('let copy = try clone(mut heap, row.bytes)', 'E122'), ('row.bytes[0] = 9', 'E110'),
            ('set(mut row.id)', 'E110'), ('let v = view(rows) let copied = v[0]', 'E122'),
            ('try buffer_push(mut rows, Row {id: 1, bytes: try buffer(u8, mut heap, 1)})', 'E172'),
            ('defer set(mut rows[0].id)', 'E172'),
        ]:
            with self.subTest(statement=statement):
                self.rejected(ROWS + 'fn take(x:Row) {} fn set(n:mut i32) {} '
                              'fn visit(rows:mut Buffer(Row))->Error!void { mut heap=system_allocator() '
                              'for row in rows { assert_equal(row.id,1) ' + statement + ' } return }', code)
        self.rejected('enum E { V([1]Buffer(u8)) } fn f(e:E) { match borrow e { '
                      'E.V(a) { let v = view(a) let copied = v[0] } } }', 'E122')
        self.rejected(WORD + 'fn build()->E { return E.V([2]u8{1,2}) } '
                      'fn f(){ match borrow build(){ E.V(_) {} } }', 'E122')

    def test_pins_are_lexical_and_use_the_whole_transitive_root(self):
        declarations = WORD + 'type Pair { e:E, flag:bool } fn set(p:mut Pair) {} '
        for arm in ('E.V(_) { set(mut p) }',
                    'E.V(bytes) { assert_equal(bytes[0],0) p.flag=true }',
                    'E.V(_) { defer set(mut p) }'):
            with self.subTest(arm=arm):
                self.rejected(declarations + 'fn f(p:mut Pair){match borrow p.e {' + arm + '}}',
                              'E172')
        self.rejected(ROWS + 'enum E {Rows(Buffer(Row))} fn take(e:E){} '
                      'fn f(e:E){ match borrow e { E.Rows(_) { take(move e) } } }', 'E172')
        self.rejected(WORD + 'fn select(a:mut [1]E)->usize { return 0 } '
                      'fn f(a:mut [1]E) { match borrow a[select(mut a)] { E.V(_) {} } }', 'E172')
        self.rejected(WORD + 'context C { e:E } fn f() using C { '
                      'match borrow context.e { E.V(_) {} } }', 'E122')

    def test_forwarded_readonly_view_returns_use_every_actual_root(self):
        for param, place, setup in [
            ('e:E', 'e', ''), ('e:mut E', 'e', ''), ('a:mut []E', 'a[0]', ''),
            ('', 'local[0]', 'let local = [1]E {E.V([2]u8{1,2})}'),
        ]:
            with self.subTest(place=place, param=param):
                self.rejected(WORD + FORWARD + 'fn bad(' + param + ')->[]u8 {' + setup
                              + ' match borrow ' + place + '{ E.V(bytes) {return forward(bytes)} } }',
                              'E171')
        self.rejected(ROWS + FORWARD + 'fn bad(rows:Buffer(Row),fallback:[]u8)->[]u8 { '
                      'for row in rows { return forward(row.bytes) } return fallback }', 'E171')
        source = (FIXTURES / 'borrowed-access-origins.crk').read_text()
        for change in ('words[0]=Word.Skip', 'fallback[0]=0'):
            with self.subTest(change=change):
                self.rejected(source + '''
                    fn conflict(words:mut [2]Word, fallback:mut [1]u8) {
                        mut i:usize=0
                        mut calls=0
                        let view = select_word(words,mut i,mut calls,fallback)
                ''' + change + ' assert_equal(view.len,1) }', 'E172')

    def test_readonly_descriptor_redirect_cannot_gain_write_access(self):
        ops = ['scratch[0]=77', 'alter(mut scratch)', 'for mut cell in scratch { cell=77 }']
        for rhs in ('view(bytes)', 'forward(bytes)', 'bytes[0..2]', 'saved'):
            for op in ops:
                with self.subTest(rhs=rhs, op=op):
                    self.rejected(WORD + FORWARD + 'fn alter(s:mut []u8){s[0]=77} ' + VISIT
                                  + 'let saved=forward(bytes) scratch=' + rhs + ' ' + op + ' } } }',
                                  'E172', 'E110')
        # Returning from the borrow ends its lexical pin. A surviving readonly
        # descriptor still has no write permission for the payload.
        self.rejected(WORD + FORWARD + VISIT + 'scratch=forward(bytes) } } scratch[0]=77 }',
                      'E172', 'E110')

    def test_deferred_mutation_observes_rebound_descriptor_at_exit(self):
        for exit_statement in ('', 'return'):
            with self.subTest(exit=exit_statement):
                self.rejected(WORD + 'fn alter(s:mut []u8){s[0]=77} ' + VISIT
                              + 'defer alter(mut scratch) scratch=view(bytes) '
                              + exit_statement + ' } } }', 'E172', 'E110')

    def test_redirect_cannot_outlive_a_nested_block_owner(self):
        for later in ('assert_equal(s[0],3)', 'defer see(s)'):
            with self.subTest(later=later):
                self.rejected('import "base:mem"\nerror Error { include mem.Error }\nfn see(v:[]u8) { assert_equal(v[0],3) } '
                              'fn visit(s:mut []u8)->Error!void { if true { '
                              'mut heap=system_allocator() let local = try buffer_fill(mut heap, 2, 3 as u8) s=local } '
                              + later + ' return }', 'E171', 'E172')

    def test_mutable_descriptors_before_loans_and_across_control_flow(self):
        for redirect in ('s=a', 'if flag {s=a}', 'if flag {} else {s=a}',
                         'while flag {s=a break}'):
            with self.subTest(redirect=redirect):
                self.rejected(WORD + DESCRIPTOR + redirect + ' ' + MATCH + MODIFY + ' ' + READ
                              + ' } } }', 'E172')
        self.rejected(WORD + DESCRIPTOR + 'mut again = flag while true { '
                      + MATCH + 'if again { ' + MODIFY + ' } } } '
                      'if again { break } s=a again=true continue } }', 'E172')
        # Replacing a different element can still write the same entire root.
        self.rejected(WORD + DESCRIPTOR + 's=a for mut cell in s {' + MATCH
                      + 'cell=E.V([2]u8{8,9}) ' + READ + ' } } } }', 'E172')
        # The alternate path overlaps the already-exclusive iteration even if
        # no store happens between the nested match and the end of the body.
        self.rejected(WORD + DESCRIPTOR + 's=a for mut cell in s {' + MATCH
                      + READ + ' } } } }', 'E172')
        self.rejected(WORD + DESCRIPTOR + 's=a for mut cell in s { '
                      'match borrow cell { E.V(bytes) { cell=E.V([2]u8{8,9}) '
                      + READ + ' } } } }', 'E172')

    def test_readonly_calls_cannot_enter_exclusive_iteration_through_a_second_path(self):
        inspect = 'fn inspect(v:[]E){match borrow v[0] {E.V(bytes){assert_equal(bytes.len,2)}}} '
        for body in ('let value=a[0]', 'inspect(a)', 'inspect(view(a))', 'inspect(a[0..1])'):
            with self.subTest(body=body):
                self.rejected(WORD + inspect + DESCRIPTOR + 's=a for mut cell in s { '
                              + body + ' } }', 'E172')
