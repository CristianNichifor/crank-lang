"""Capability block and standalone try syntax from the two self-host drivers."""
import unittest

from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class ContextTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_unsafe_blocks_preserve_nested_statements(self):
        for body in ('unsafe {}', 'unsafe // body\n { unsafe {} }; done()',
                     'mut at: usize = 0 unsafe { at = ptr.address(ptr.of(ref p)) } return at',
                     'unsafe { let region = try open() if ok { use(region) } return }'):
            with self.subTest(body=body):
                self.assert_matches_frontend('fn f(){ ' + body + ' }')

    def test_aligned_c_record_and_distinct_policy(self):
        self.assert_matches_frontend(
            'pub distinct type Key = u64 { wrap, unwrap } '
            'keypolicy ByKey(Key) { hash: h, equal: eq } '
            'extern "C" type Slots { first: u32 align(64) second: u64 } '
            'impl Equal for Slots from fields '
            'fn read(slot:ref Slots) -> Key { unsafe { return Key.wrap(slot.second) } }',
            steps=500000)

    def test_task_scope_initializer_and_spawn_operand(self):
        source = (parser.ROOT / 'tests/pass/task-givable.crk').read_text()
        self.assert_matches_frontend(source, steps=1500000)
        self.assert_matches_frontend(
            'fn run() { try task_scope outer = task.scope(ex, task.Policy.join_all) { '
            'try task_scope inner = task.scope(ex, task.Policy.fail_fast) { '
            'let a = try spawn inner, f(42) print(try task.join(move a)) } } }',
            steps=500000)

    def test_task_spellings_only_introduce_scope_and_spawn_in_context(self):
        self.assert_matches_frontend(
            'fn task_scope(spawn:i32) -> i32 { return spawn } '
            'fn spawn(task_scope:i32) -> i32 { return task_scope } '
            'fn f(){ print(task_scope(2), spawn(3)) }')
        for source in ('fn f(){ try task_scope s = {} }', 'fn f(){ let a = try spawn s, }'):
            with self.subTest(source=source):
                _, diagnostic = _python_tree(source)
                self.assertIsNotNone(diagnostic)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                token = diagnostic.token
                self.assertEqual((error[0], *map(int, error[2:])),
                                 (diagnostic.code, token.start, token.end, token.line, token.col))

    def test_driver_entry_points(self):
        for file in ('driver.crk', 'parser-driver.crk'):
            with self.subTest(file=file):
                source = (parser.ROOT / 'selfhost' / file).read_text()
                self.assert_matches_frontend(source[source.index('fn main('):])

    def test_nested_blocks_and_try(self):
        self.assert_matches_frontend(
            'fn f(){ with IO = stream { with Net = open() { try write() } '
            'try result; } with Clock = clock() {} }')

    def test_record_initializer_cannot_be_mistaken_for_the_body(self):
        for name in ('Stream', 'io.Stream'):
            source = 'fn f(){ with IO = ' + name + ' // header\n {} {} }'
            self.assert_matches_frontend(source)

    def test_driver_pipeline_keeps_nested_statement_boundaries(self):
        self.assert_matches_frontend(
            'module sample\nimport "core:io"\nimport "core:host" as core_host\n'
            'fn drive(host: core_host.Host) -> io.Error!u32 { '
            'mut total: u32 = 0 with IO = core_host.stdio(host) { '
            'mut heap = system_allocator() let data = try io.read_all(mut heap) '
            'for byte in view(data) { match byte { '
            "'0', '1' { total += (byte - '0') as u32 } "
            '_ { total += byte as u32 & 1 } } } print(total) } return total }',
            steps=500000)

    def test_context_diagnostic_spans(self):
        for body in ('with = 0 {}', 'with error = value {}', 'with IO stream {}',
                     'with IO = stream() return', 'with IO = get() { try }'):
            with self.subTest(body=body):
                source = 'fn f(){ ' + body + ' }'
                _, diagnostic = _python_tree(source)
                self.assertIsNotNone(diagnostic)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual((error[0], int(error[2]), int(error[3])),
                                 (diagnostic.code, diagnostic.token.start, diagnostic.token.end))

    def test_scoped_counter_declarations_and_deferred_calls(self):
        source = (parser.ROOT / 'examples/direct-capabilities.crk').read_text()
        self.assert_matches_frontend(source[:source.index('export extern')], steps=500000)
        self.assert_matches_frontend(
            'pub context State { private: i32, nested: mut types.List(Item); bytes: []u8 } '
            'context Empty {} fn f() using State { if ready { defer work() } '
            'else { y = 1 defer cleanup(); defer context.nested } }')

    def test_context_and_defer_diagnostic_spans(self):
        for source in ('context State { private value: i32 }', 'pub context X { private // note\n key: u8 }',
                       'context Box(T) {}', 'context C = X', 'context C {value:mut }',
                       'fn f(){ defer }', 'fn f(){ defer finish( }'):
            with self.subTest(source=source):
                _, diagnostic = _python_tree(source)
                self.assertIsNotNone(diagnostic)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                token = diagnostic.token
                self.assertEqual((error[0], *map(int, error[2:])),
                                 (diagnostic.code, token.start, token.end, token.line, token.col))
