"""Effect propagation fails closed on a Cleanup body it cannot read and marks every vertex of joined cycles."""
import unittest
from unittest import mock

from crank_lang.frontend.frontend import Node
from crank_lang.semantics import function_effects
from crank_lang.semantics.function_effects import (
    _FLAGS, _reached_origins, check_compute_worker_effects, compute_function_effects)


class _Token:
    file = 'test'

    def __init__(self, line, col=1):
        self.line, self.col = line, col


class _FakeIR:
    records = {}
    native_providers = {}
    foreign_functions = {}

    def __init__(self, functions, cleanups=None):
        self.functions = functions
        self.cleanups = cleanups or {}

    def call_parts(self, node):
        return node.children[0].value, node.children[1:]


class _Drops:
    """Cleanup edges as the test names them, in place of DropCalls."""
    def __init__(self, ir):
        self.ir = ir

    def of_function(self, function):
        return dict(self.ir.cleanups.get(function.value, {}))


def _fn(name, line, *body):
    return Node('fn', _Token(line), name, children=list(body), attrs={'params': []})


def _call(target, line, col=5):
    return Node('call', _Token(line, col), children=[Node('name', _Token(line, col), target)])


def _loop(line):
    return Node('while', _Token(line, 2), children=[Node('literal', _Token(line, 8), True)], attrs={'body': []})


def _bind(line):
    return Node('bind', _Token(line, 3), 'held', children=[Node('literal', _Token(line, 9), 1)])


def _with_drops(run):
    with mock.patch.object(function_effects, 'DropCalls', _Drops):
        return run()


class CleanupEdgeTests(unittest.TestCase):
    def program(self):
        return _FakeIR({
            'holder': _fn('holder', 2),
            'owner': _fn('owner', 4),
            'quiet': _fn('quiet', 5),
            'tidy': _fn('tidy', 6, _loop(6)),
            'user': _fn('user', 3, _call('holder', 3)),
        }, {'holder': {'gone': _bind(2)}, 'owner': {'tidy': _bind(4)}})

    def test_cleanup_body_outside_the_program_is_unknown(self):
        report = _with_drops(lambda: compute_function_effects(self.program()))
        holder = report['holder']
        self.assertTrue(all(holder[flag] for flag in _FLAGS))
        self.assertEqual(holder['reasons'], ['cleanup-body-unavailable:gone'])
        for flag in _FLAGS:
            origin = holder['origins'][flag]
            self.assertEqual((origin['operation'], origin['line'], origin['column'], origin['call_chain']),
                             ('cleanup-body-unavailable:gone', 2, 3, ['holder']), flag)
        user = report['user']
        self.assertTrue(all(user[flag] for flag in _FLAGS))
        self.assertEqual(user['reasons'], ['callee:holder'])
        self.assertEqual(user['origins']['may_unknown']['call_chain'], ['user', 'holder'])
        self.assertFalse(any(report['quiet'][flag] for flag in _FLAGS))

    def test_cleanup_body_of_the_program_stays_an_edge(self):
        report = _with_drops(lambda: compute_function_effects(self.program()))
        owner = report['owner']
        self.assertEqual([flag for flag in _FLAGS if owner[flag]], ['may_diverge'])
        self.assertEqual(owner['reasons'], ['callee:tidy'])
        self.assertEqual(owner['origins']['may_diverge']['call_chain'], ['owner', 'tidy'])

    def test_compute_worker_refuses_what_reaches_the_missing_body(self):
        ir = self.program()
        found = _with_drops(lambda: _reached_origins(ir, {'user', 'owner'}, ('may_unknown', 'may_io')))
        self.assertEqual(found['owner'], {})
        self.assertEqual(found['user']['may_unknown']['call_chain'], ['user', 'holder'])
        self.assertEqual(found['user']['may_io']['operation'], 'cleanup-body-unavailable:gone')
        with self.assertRaisesRegex(ValueError, 'forbids unknown: cleanup-body-unavailable:gone at test:2:3'):
            _with_drops(lambda: check_compute_worker_effects(ir, ['user']))
        _with_drops(lambda: check_compute_worker_effects(ir, ['owner', 'quiet']))


class JoinedCycleTests(unittest.TestCase):
    def test_every_vertex_of_cycles_that_share_a_function_may_diverge(self):
        # a <-> b and b <-> c: the walk from c ends on a visited function and places no second witness.
        ir = _FakeIR({
            'a': _fn('a', 1, _call('b', 1)),
            'b': _fn('b', 2, _call('a', 2), _call('c', 2, 9)),
            'c': _fn('c', 3, _call('b', 3)),
            'leaf': _fn('leaf', 4),
            'tail': _fn('tail', 5, _call('c', 5), _call('leaf', 5, 9)),
        })
        report = compute_function_effects(ir)
        for name in ('a', 'b', 'c', 'tail'):
            self.assertEqual([flag for flag in _FLAGS if report[name][flag]], ['may_diverge'], name)
            self.assertIn('recursive-call-cycle', report[name]['reasons'], name)
            self.assertEqual(report[name]['origins']['may_diverge']['operation'], 'recursive-call-cycle', name)
        self.assertFalse(any(report['leaf'][flag] for flag in _FLAGS))
        self.assertEqual(report['leaf']['reasons'], [])
        chains = {name: report[name]['origins']['may_diverge']['call_chain'] for name in ('a', 'b', 'c', 'tail')}
        self.assertEqual(chains, {'a': ['a'], 'b': ['b', 'a'], 'c': ['c', 'b', 'a'], 'tail': ['tail', 'c', 'b', 'a']})
        self.assertEqual(report['tail']['reasons'], ['callee:c', 'recursive-call-cycle'])


if __name__ == '__main__':
    unittest.main()
