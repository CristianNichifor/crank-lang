"""Private checked-IR recognition of two direct reads, before pool dispatch."""
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.ir.immutable_ir import freeze_function, thaw_function_with_context
from crank_lang.semantics.task_file_candidates import file_read_pair
from crank_lang.semantics.task_report import report
from tools.checks.conformance import checked


FIRST = 'let first = try spawn tasks, fs.read(mut left, mut a)'
SECOND = 'let second = try spawn tasks, fs.read_at(mut right, mut b, 0)'


class TaskFileCandidateTests(unittest.TestCase):
    def program(self, body, *, executor='task.parallel(host)', policy='join_all', before=''):
        source = f'''import "core:host" as core_host
import "core:fs"
error Error {{ include fs.Error, include task.Error }}
fn position() -> u64 {{ print("position") return 1 }}
fn relay(file: mut core_host.FileAccess, room: mut []u8) -> fs.Error!usize {{
    return fs.read(mut file, mut room)
}}
fn cancellable(file: mut core_host.FileAccess, room: mut []u8) -> Error!usize {{
    return try fs.read(mut file, mut room)
}}
fn read(file: mut core_host.FileAccess, room: mut []u8) -> fs.Error!usize {{ return 0 }}
fn work(host: ref Host, left: mut core_host.FileAccess, right: mut core_host.FileAccess,
        a: mut []u8, b: mut []u8, offset: u64, executor: task.Executor) -> Error!void {{
    {before}
    try task_scope tasks = task.scope({executor}, task.Policy.{policy}) {{
        {body}
    }}
}}
fn main() {{}}
'''
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'program.crk'
            path.write_text(source, encoding='utf-8')
            ir = checked(path)
        return ir, next(node for node in ir.functions['work'].children if node.attrs.get('match_scope'))

    def test_adjacent_direct_reads_keep_their_implicit_joins(self):
        for position in ('0', 'offset'):
            with self.subTest(position=position):
                ir, scope = self.program(FIRST + '\n' + SECOND.replace(', 0)', f', {position})'))
                before = ir.dump()
                executor, first, second = scope.attrs['body'][:3]
                self.assertEqual(file_read_pair(scope, ir), (executor, first, second))
                self.assertEqual(ir.dump(), before)
                self.assertNotIn('task_parallel', first.attrs)
                self.assertNotIn('task_parallel', second.attrs)

    def test_conditional_report_preserves_defaults_and_distinguishes_scoped_handles(self):
        ir, scope = self.program(FIRST + '\n' + SECOND, before='''if offset == 1 {
            try task_scope other = task.scope(task.sequential(), task.Policy.join_all) {
                let first = try spawn other, fs.read(mut left, mut a)
                let second = try spawn other, fs.read(mut right, mut b)
            }
        }''')
        before = ir.dump()
        ordinary = report(ir)
        self.assertEqual(len(ordinary), 4)
        self.assertTrue(all(entry['runs'] == 'caller' and 'conditional' not in entry for entry in ordinary))
        preview = report(ir, experimental_file_pairs=True)
        for entry, companion in zip(preview[2:], ('second', 'first'), strict=True):
            metadata = entry.pop('conditional')
            self.assertEqual(metadata['kind'], 'guarded_file_read_pair')
            self.assertEqual(metadata['companion'], companion)
            self.assertIn('distinct regular held files', metadata['condition'])
        self.assertEqual(preview, ordinary)
        self.assertEqual(report(ir), ordinary)
        self.assertEqual(ir.dump(), before)

    def test_guarded_pair_does_not_cross_while_mutable_iteration_task_or_wait_boundaries(self):
        nested = """ {
            try task_scope other = task.scope(task.parallel(host), task.Policy.join_all) {
                let first = try spawn other, fs.read(mut left, mut a)
                let second = try spawn other, fs.read(mut right, mut b)
            }
        }"""
        for outer in ('while offset == 1', 'mut values = [2]u64 { 0, 1 } for mut pos in values',
                      'try task_scope parent = task.scope(task.parallel(host), task.Policy.join_all)',
                      'if offset == 1'):
            with self.subTest(outer=outer):
                ir, _ = self.program(FIRST + '\n' + SECOND, before=outer + nested)
                if outer.startswith('if'):
                    ir.functions['work'].children[0].attrs['task_wait'] = ['outer']
                preview = report(ir, experimental_file_pairs=True)
                self.assertEqual(['conditional' in entry for entry in preview], [False, False, True, True])

    def test_range_requires_checked_index_step_and_no_latches_or_waits(self):
        nested = """for pos in 0..offset {
            try task_scope other = task.scope(task.parallel(host), task.Policy.join_all) {
                let first = try spawn other, fs.read(mut left, mut a)
                let second = try spawn other, fs.read_at(mut right, mut b, pos)
            }
        }"""
        def eligible(ir):
            return ['conditional' in entry for entry in report(ir, experimental_file_pairs=True)]

        ir, scope = self.program(FIRST + '\n' + SECOND, before=nested)
        self.assertEqual(eligible(ir), [True] * 4)
        loop = scope.attrs['body'][-1]
        step = loop.attrs['body'][-1]
        for boundary in (scope, loop, step):
            boundary.attrs['task_wait'] = ['outer']
            self.assertEqual(eligible(ir), [False, False, True, True])
            del boundary.attrs['task_wait']
        step.children[0].attrs['binding'] = -1
        self.assertEqual(eligible(ir), [False, False, True, True])
        ir, _ = self.program(FIRST + '\n' + SECOND, before='for row in 0..2 { ' + nested + ' }')
        self.assertEqual(eligible(ir), [True] * 4)
        latched = nested.replace('try task_scope', 'if pos == 0 { continue } try task_scope')
        ir, _ = self.program(FIRST + '\n' + SECOND, before=latched)
        self.assertEqual(eligible(ir), [False, False, True, True])

    def test_conditional_report_requires_native_eligibility(self):
        for body in (FIRST.replace('fs.read', 'relay') + '\n' + SECOND,
                     FIRST + '\nprint("inline")\n' + SECOND,
                     FIRST + '\n' + SECOND.replace(', 0)', ', position())')):
            with self.subTest(body=body):
                ir, _ = self.program(body)
                self.assertEqual(report(ir, experimental_file_pairs=True), report(ir))
        ir, scope = self.program(FIRST + '\n' + SECOND)
        ordinary = report(ir)
        scope.attrs['latched'] = True
        self.assertEqual(report(ir, experimental_file_pairs=True), ordinary)
        del scope.attrs['latched']
        call = scope.attrs['body'][1].children[0]
        held = call.attrs.pop('task_holds')
        self.assertEqual(report(ir, experimental_file_pairs=True), ordinary)
        call.attrs['task_holds'] = held
        target, _ = ir.call_parts(call)
        record = ir.records[ir.functions[target].attrs['params'][0].attrs['type'].name]
        record.attrs['capability'] = False
        self.assertEqual(report(ir, experimental_file_pairs=True), ordinary)

    def test_other_scope_policies_and_undefined_executor_are_rejected(self):
        body = FIRST + '\n' + SECOND
        for options in ({'executor': 'task.sequential()'}, {'executor': 'executor'}):
            with self.subTest(options=options):
                ir, scope = self.program(body, **options)
                self.assertIsNone(file_read_pair(scope, ir))
        # Direct fs.Error lacks task.Error, so a valid fail_fast scope must
        # use cancellation-aware wrappers instead of these two direct calls.
        with self.assertRaises(Fault) as caught:
            self.program(body, policy='fail_fast')
        self.assertEqual(caught.exception.diagnostic.code, 'E311')
        ir, scope = self.program(FIRST.replace('fs.read', 'cancellable') + '\n'
                                 + 'let second = try spawn tasks, cancellable(mut right, mut b)', policy='fail_fast')
        self.assertIsNone(file_read_pair(scope, ir))

    def test_forwarding_other_effects_and_complex_arguments_are_rejected(self):
        for second in (
            'let second = try spawn tasks, relay(mut right, mut b)',
            'let second = try spawn tasks, read(mut right, mut b)',
            'let second = try spawn tasks, fs.write(mut right, b)',
            SECOND.replace(', 0)', ', position())'),
            SECOND.replace(', 0)', ', offset + 1)'),
            SECOND.replace('mut b,', 'mut b[0..1],'),
        ):
            with self.subTest(second=second):
                ir, scope = self.program(FIRST + '\n' + second)
                self.assertIsNone(file_read_pair(scope, ir))

    def test_other_work_and_nonimplicit_joins_break_the_pair(self):
        for middle in ('print("inline")', 'let size = try fs.size(ref right)',
                       'let count = try task.join(move first)'):
            with self.subTest(middle=middle):
                ir, scope = self.program(FIRST + '\n' + middle + '\n' + SECOND)
                self.assertIsNone(file_read_pair(scope, ir))
        ir, scope = self.program(FIRST + '\n' + SECOND + '\ntask.request_cancel(tasks)')
        self.assertIsNone(file_read_pair(scope, ir))

    def test_aliases_are_rejected_and_incomplete_loan_facts_do_not_qualify(self):
        for second in (SECOND.replace('mut b,', 'mut a,'), SECOND.replace('mut right,', 'mut left,')):
            with self.subTest(second=second), self.assertRaises(Fault) as caught:
                self.program(FIRST + '\n' + second)
            self.assertEqual(caught.exception.diagnostic.code, 'E172')

        ir, scope = self.program(FIRST + '\n' + SECOND)
        first, second = scope.attrs['body'][1:3]
        first_call, second_call = first.children[0], second.children[0]
        self.assertIsNotNone(file_read_pair(scope, ir))
        # A future analysis must reject unknown or intersecting backing roots,
        # even though the direct argument binding IDs are distinct.
        held = second_call.attrs['task_holds']
        second_call.attrs['task_holds'] = held + first_call.attrs['task_holds']
        self.assertIsNone(file_read_pair(scope, ir))
        del second_call.attrs['task_holds']
        self.assertIsNone(file_read_pair(scope, ir))
        second_call.attrs['task_holds'] = held
        scope.attrs['body'][-2:] = reversed(scope.attrs['body'][-2:])
        self.assertIsNone(file_read_pair(scope, ir))

    def test_borrowed_position_requires_known_disjoint_origins(self):
        ir, scope = self.program(FIRST + '\n' + SECOND.replace(', 0)', ', at)'),
                                 before='mut value: u64 = 10 let at = mut value')
        self.assertIsNotNone(file_read_pair(scope, ir))
        first, second = scope.attrs['body'][1:3]
        _, arguments = ir.call_parts(second.children[0])
        position = ir.binding_info[arguments[2].attrs['binding']]
        self.assertTrue(position.pop('origins'))
        self.assertIsNone(file_read_pair(scope, ir))
        for roots in (set(), {-1}, set(first.children[0].attrs['task_holds'])):
            with self.subTest(roots=roots):
                position['origins'] = roots
                self.assertIsNone(file_read_pair(scope, ir))
                self.assertEqual(report(ir, experimental_file_pairs=True), report(ir))

    def test_partial_backing_loan_is_rejected_even_with_both_argument_bindings(self):
        ir, scope = self.program(FIRST + '\n' + SECOND.replace('mut right,', 'mut alias,'),
                                 before='let alias = mut right')
        second = scope.attrs['body'][2]
        second_call = second.children[0]
        held = second_call.attrs['task_holds']
        self.assertEqual(len(held), 3)  # file alias, its owner, and destination
        self.assertIsNotNone(file_read_pair(scope, ir))
        _, arguments = ir.call_parts(second_call)
        second_call.attrs['task_holds'] = [arg.children[0].attrs['binding'] for arg in arguments[:2]]
        self.assertIsNone(file_read_pair(scope, ir))
        before = ir.dump()
        for entry in report(ir, explain_file_pairs=True):
            self.assertEqual(entry['runs'], 'caller')
            self.assertIn('complete loans', entry['file_pair_excluded'])
            self.assertNotIn('conditional', entry)
        self.assertEqual(ir.dump(), before)
        second_call.attrs['task_holds'] = held
        del ir.binding_info[second.attrs['binding']]['origins']
        self.assertIsNone(file_read_pair(scope, ir))

    def test_missing_executor_wait_and_result_facts_reject_the_pair(self):
        ir, scope = self.program(FIRST + '\n' + SECOND)
        executor, first, second = scope.attrs['body'][:3]
        self.assertIsNotNone(file_read_pair(scope, ir))
        executor.attrs['task_wait'] = ['outer']
        self.assertIsNone(file_read_pair(scope, ir))
        del executor.attrs['task_wait']
        target, _ = ir.call_parts(second.children[0])
        function = ir.functions[target]
        del function.attrs['return']
        self.assertIsNone(file_read_pair(scope, ir))

    def test_snapshot_preserves_complete_backing_loans_for_eligibility(self):
        ir, scope = self.program(FIRST + '\n' + SECOND.replace('mut right,', 'mut alias,'),
                                 before='let alias = mut right')
        self.assertIsNotNone(file_read_pair(scope, ir))
        snapshot = freeze_function(ir, 'work')
        function, bindings, _ = thaw_function_with_context(snapshot)
        restored_ir = replace(ir, functions={**ir.functions, 'work': function}, binding_info=bindings)
        restored_scope = next(node for node in function.children if node.attrs.get('match_scope'))
        executor, first, second = restored_scope.attrs['body'][:3]
        for original, restored in zip(scope.attrs['body'][1:3], (first, second)):
            identity = restored.attrs['binding']
            held = restored.children[0].attrs['task_holds']
            self.assertEqual(held, original.children[0].attrs['task_holds'])
            self.assertEqual(bindings[identity]['origins'], set(held))
            self.assertEqual(bindings[identity]['origins'], ir.binding_info[identity]['origins'])
        self.assertEqual(file_read_pair(restored_scope, restored_ir), (executor, first, second))

        call = second.children[0]
        _, arguments = restored_ir.call_parts(call)
        direct_roots = [arg.children[0].attrs['binding'] for arg in arguments[:2]]
        self.assertEqual(len(set(call.attrs['task_holds']) - set(direct_roots)), 1)
        call.attrs['task_holds'] = direct_roots
        self.assertIsNone(file_read_pair(restored_scope, restored_ir))
        self.assertIsNotNone(file_read_pair(scope, ir))
