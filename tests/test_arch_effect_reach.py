"""The compute-worker effect check reads only the functions its roots reach and reports as the full analysis."""
from pathlib import Path
import random
import tempfile
import unittest

from tools.checks.conformance import checked
from crank_lang.frontend.frontend import Node
from crank_lang.semantics import function_effects
from crank_lang.semantics.function_effects import (
    _COMPUTE_FORBIDDEN, _describe_origin, _reached_origins, check_compute_worker_effects, compute_function_effects)


class _Token:
    file = 'test'

    def __init__(self, line, col=1):
        self.line, self.col = line, col


class _FakeIR:
    records = {}
    native_providers = {}

    def __init__(self, functions, foreign=()):
        self.functions = functions
        self.foreign_functions = dict.fromkeys(foreign)

    def call_parts(self, node):
        return node.children[0].value, node.children[1:]


def _function(name, line, callees=(), intrinsics=(), indirect=False, loop=False):
    token = _Token(line)
    body = [Node('call', _Token(line, 10 + column), children=[Node('name', token, callee)])
            for column, callee in enumerate((*intrinsics, *callees))]
    if indirect:
        body.append(Node('call', _Token(line, 90), children=[Node('name', token, 'held')], attrs={'indirect': True}))
    if loop:
        body.append(Node('while', _Token(line, 95), children=[Node('literal', token, True)]))
    return Node('fn', token, name, children=body, attrs={'params': []})


def _outcome(run):
    try:
        return run()
    except (ValueError, KeyError) as error:
        return type(error).__name__, str(error)


def _whole_program_check(ir, roots):
    """The check as it read the report of the whole program before roots limited the scan."""
    summaries = compute_function_effects(ir, roots=set(roots))
    for name in sorted(set(roots)):
        for flag in _COMPUTE_FORBIDDEN:
            if summaries[name][flag]:
                witness = summaries[name]['origins'][flag]
                origin = _describe_origin(witness['operation'], witness['call_chain'], witness['file'],
                                          witness['line'], witness['column'])
                raise ValueError(f'compute-only worker forbids {flag.removeprefix("may_")}: {origin}')


class EffectReachTests(unittest.TestCase):
    def scanned(self, run):
        names, direct = [], function_effects._direct_effects

        def record(ir, function, drops):
            names.append(function.value)
            return direct(ir, function, drops)

        function_effects._direct_effects = record
        try:
            outcome = _outcome(run)
        finally:
            function_effects._direct_effects = direct
        return outcome, names

    def assert_same_as_whole_program(self, ir, root_sets):
        full = compute_function_effects(ir)
        for roots in root_sets:
            expected = {name: {flag: full[name]['origins'][flag] for flag in _COMPUTE_FORBIDDEN if full[name][flag]}
                        for name in sorted(roots)}
            found = _reached_origins(ir, roots, _COMPUTE_FORBIDDEN)
            self.assertEqual(found, expected, roots)
            self.assertEqual(list(found), list(expected), roots)
            self.assertEqual(_outcome(lambda: check_compute_worker_effects(ir, roots)),
                             _outcome(lambda: _whole_program_check(ir, roots)), roots)

    def graph_ir(self):
        # 'a0' is not reached from the workers, sorts first and offers an equally short chain to each effect.
        # 'ring*' is a cycle that 'a0' enters at another function than the workers do.
        return _FakeIR({
            'a0': _function('a0', 1, callees=['ring2', 'shout', 'store']),
            'far': _function('far', 2, callees=['mid_b', 'mid_a']),
            'mid_a': _function('mid_a', 3, callees=['shout']),
            'mid_b': _function('mid_b', 4, callees=['shout', 'store']),
            'shout': _function('shout', 5, intrinsics=['print']),
            'store': _function('store', 6, intrinsics=[sorted(function_effects._ALLOCATE)[0]]),
            'ring1': _function('ring1', 7, callees=['ring2']),
            'ring2': _function('ring2', 8, callees=['ring3']),
            'ring3': _function('ring3', 9, callees=['ring1', 'quiet']),
            'quiet': _function('quiet', 10, loop=True),
            'ring_out': _function('ring_out', 11, callees=['ring_back', 'outside']),
            'ring_back': _function('ring_back', 12, callees=['ring_out']),
            'outside': _function('outside', 13, callees=['c_symbol']),
            'holder': _function('holder', 14, callees=['quiet'], indirect=True),
            'unused': _function('unused', 15, callees=['holder', 'far'], intrinsics=['future_builtin']),
        }, foreign=['c_symbol'])

    def test_each_root_reports_the_witness_of_the_whole_program(self):
        ir = self.graph_ir()
        self.assert_same_as_whole_program(ir, [{name} for name in ir.functions])
        self.assert_same_as_whole_program(ir, [{'far', 'ring1'}, {'quiet', 'ring3'}, {'ring_back', 'far'},
                                               set(ir.functions)])

    def test_only_reached_functions_are_scanned(self):
        ir = self.graph_ir()
        for roots, reached in (({'quiet'}, ['quiet']), ({'ring1'}, ['quiet', 'ring1', 'ring2', 'ring3']),
                               ({'mid_a', 'quiet'}, ['mid_a', 'quiet', 'shout']), (set(), [])):
            outcome, names = self.scanned(lambda: check_compute_worker_effects(ir, roots))
            self.assertEqual(sorted(names), reached)
            self.assertEqual(outcome, _outcome(lambda: _whole_program_check(ir, roots)))
        _, names = self.scanned(lambda: compute_function_effects(ir, roots={'quiet'}))
        self.assertEqual(names, sorted(ir.functions))

    def test_failure_causes_name_recursion_indirect_and_foreign_calls(self):
        ir = self.graph_ir()
        check_compute_worker_effects(ir, ['ring1', 'quiet'])  # recursion and loops are left to the worker runtime
        cases = {
            'far': 'compute-only worker forbids io: io:print at test:5:10; call chain: far -> mid_a -> shout -> io:print',
            'store': 'compute-only worker forbids allocate',
            'holder': 'compute-only worker forbids unknown: indirect-call at test:14:90; call chain: holder -> indirect-call',
            'ring_back': 'compute-only worker forbids unknown: foreign-call:c_symbol at test:13:10; '
                         'call chain: ring_back -> ring_out -> outside -> foreign-call:c_symbol',
            'unused': 'compute-only worker forbids unknown: unknown-intrinsic:future_builtin at test:15:10',
        }
        for root, message in cases.items():
            with self.assertRaises(ValueError) as refused:
                check_compute_worker_effects(ir, [root])
            self.assertIn(message, str(refused.exception))
        # The first root by name decides, as before.
        with self.assertRaises(ValueError) as refused:
            check_compute_worker_effects(ir, ['store', 'holder', 'far'])
        self.assertIn(cases['far'], str(refused.exception))

    def test_unknown_roots_and_the_cycle_witness_keep_failing_closed(self):
        ir = self.graph_ir()
        self.assertEqual(_outcome(lambda: check_compute_worker_effects(ir, ['quiet', 'missing'])), ('KeyError', "'missing'"))
        self.assertEqual(_outcome(lambda: check_compute_worker_effects(ir, ['zzz', 'far']))[0], 'ValueError')
        for roots in (['quiet', 'missing'], ['zzz', 'far'], ['absent']):
            self.assertEqual(_outcome(lambda: check_compute_worker_effects(ir, roots)),
                             _outcome(lambda: _whole_program_check(ir, roots)))
        # The whole program places the cycle witness, here from 'a0', which no worker reaches.
        self.assertEqual(compute_function_effects(ir)['ring1']['origins']['may_diverge']['call_chain'], ['ring1', 'ring2'])
        with self.assertRaises(ValueError):
            _reached_origins(ir, {'ring1'}, ('may_io', 'may_diverge'))

    def test_generated_call_graphs_report_as_the_whole_program(self):
        intrinsics = ['print', sorted(function_effects._ALLOCATE)[0], 'identity_token', 'future_builtin']
        for seed in range(12):
            choose = random.Random(seed)
            names = [f'f{index:02}' for index in range(40)]
            choose.shuffle(names)
            functions = {}
            for line, name in enumerate(names, 1):
                callees = choose.sample(names, choose.choice((0, 0, 1, 1, 2, 3)))
                effects = [choose.choice(intrinsics)] if choose.random() < 0.12 else []
                functions[name] = _function(name, line, callees, effects, indirect=choose.random() < 0.04,
                                            loop=choose.random() < 0.1)
            ir = _FakeIR(functions)
            self.assert_same_as_whole_program(ir, [{name} for name in names] + [set(choose.sample(names, 5))])

    def test_lowered_program_with_cleanup_reports_as_the_whole_program(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'program.crk'
            path.write_text(SOURCE)
            ir = checked(path)
        self.assert_same_as_whole_program(ir, [{name} for name in ir.functions])
        outcome, names = self.scanned(lambda: check_compute_worker_effects(ir, ['holds']))
        self.assertEqual(outcome[0], 'ValueError')
        self.assertIn('compute-only worker forbids io', outcome[1])
        self.assertIn('report', names)
        self.assertNotIn('scalar', names)
        self.assertLess(len(names), len(ir.functions))
        outcome, names = self.scanned(lambda: check_compute_worker_effects(ir, ['pure_rec']))
        self.assertEqual((outcome, names), (None, ['pure_rec']))


SOURCE = '''
import "base:cleanup"
type Noisy {id:i32}
impl cleanup.Cleanup for Noisy {fn cleanup(self:mut Self) {report(self.id)}}
fn report(id:i32) {print(id)}
type Quiet {id:i32}
impl cleanup.Cleanup for Quiet {fn cleanup(self:mut Self) {self.id=0}}
fn holds()->i32 {let noisy = Noisy {id:1} return noisy.id}
fn calm()->i32 {let quiet = Quiet {id:2} return quiet.id}
fn relay()->i32 {return holds() + calm()}
fn scalar(x:i32)->i32 {return x}
fn pure_rec(n:i32)->i32 {if n>0 {return pure_rec(n-1)} return 0}
fn odd(n:i32)->i32 {if n>0 {return even(n-1)} return scalar(0)}
fn even(n:i32)->i32 {if n>0 {return odd(n-1)} return relay()}
fn observe()->u64 {return identity_token()}
'''


if __name__ == '__main__':
    unittest.main()
