"""Effect inference reads the seeds once and searches once per set of observers, and reports as before."""
from collections import deque
import json
import unittest

from crank_lang.frontend.frontend import Node
from crank_lang.semantics import function_effects
from crank_lang.semantics.function_effects import (
    _FLAGS, _callers, _path_finder, _reached_origins, compute_function_effects)


class _Token:
    file = 'test'

    def __init__(self, line, col=1):
        self.line, self.col = line, col


class _FakeIR:
    records = {}
    native_providers = {}
    foreign_functions = {}

    def __init__(self, functions):
        self.functions = functions

    def call_parts(self, node):
        return node.children[0].value, node.children[1:]


def _fn(name, line, *body):
    return Node('fn', _Token(line), name, children=list(body), attrs={'params': []})


def _call(target, line, col=5):
    return Node('call', _Token(line, col), children=[Node('name', _Token(line, col), target)])


def _loop(line):
    return Node('while', _Token(line, 2), children=[Node('literal', _Token(line, 8), True)], attrs={'body': []})


def _add(line):
    at = _Token(line, 3)
    return Node('binary', at, '+', children=[Node('name', at, 'a'), Node('literal', at, 1)])


def _unknown(line):
    return Node('future_statement', _Token(line, 4))


def _chain(length):
    names = [f'f{index:03d}' for index in range(length)]
    functions = {name: _fn(name, line, _call(following, line))
                 for line, (name, following) in enumerate(zip(names, names[1:]), 1)}
    functions[names[-1]] = _fn(names[-1], length, _loop(length), _add(length))
    return names, _FakeIR(functions)


def _diamond():
    return _FakeIR({
        'top': _fn('top', 1, _call('left', 1), _call('right', 1, 9)),
        'left': _fn('left', 2, _call('base', 2)),
        'right': _fn('right', 3, _loop(3), _call('base', 3)),
        'base': _fn('base', 4, _unknown(4)),
    })


def _cycle():
    return _FakeIR({
        'a': _fn('a', 1, _call('b', 1)),
        'b': _fn('b', 2, _call('c', 2)),
        'c': _fn('c', 3, _call('a', 3)),
        'd': _fn('d', 4, _call('a', 4)),
        'e': _fn('e', 5, Node('return', _Token(5), children=[Node('literal', _Token(5, 8), 1)])),
        'self': _fn('self', 6, _call('self', 6), _add(6)),
    })


def _scan_per_flag(seeds, reverse, flags):
    """The search as it was: the seeds read again and a search of its own for each flag."""
    def first_paths(flag):
        following = {name: None for name, (direct, _) in seeds.items() if flag in direct}
        pending = deque(following)
        while pending:
            target = pending.popleft()
            for caller in reverse[target]:
                if caller not in following:
                    following[caller] = target
                    pending.append(caller)
        return following
    return first_paths


def _as_before(run):
    original = function_effects._path_finder
    function_effects._path_finder = _scan_per_flag
    try:
        return run()
    finally:
        function_effects._path_finder = original


class EffectInferenceScalingTests(unittest.TestCase):
    def graphs(self):
        return {'chain': _chain(40)[1], 'diamond': _diamond(), 'cycle': _cycle()}

    def test_reports_match_a_search_per_flag(self):
        reached = tuple(flag for flag in _FLAGS if flag != 'may_diverge')
        for label, ir in self.graphs().items():
            names = sorted(ir.functions)
            for options in ({}, {'origins': False}, {'roots': set(names[::2])}, {'roots': set()}):
                found = json.dumps(compute_function_effects(ir, **options))
                expected = _as_before(lambda: json.dumps(compute_function_effects(ir, **options)))
                self.assertEqual(found, expected, (label, options))
            for roots in (set(names), set(names[1::2]), {names[0]}):
                found = json.dumps(_reached_origins(ir, roots, reached))
                expected = _as_before(lambda: json.dumps(_reached_origins(ir, roots, reached)))
                self.assertEqual(found, expected, (label, sorted(roots)))

    def test_chain_reports_each_suffix(self):
        names, ir = _chain(200)
        report = compute_function_effects(ir)
        self.assertEqual(list(report), names)
        for index, name in enumerate(names):
            summary = report[name]
            self.assertEqual([flag for flag in _FLAGS if summary[flag]], ['may_trap', 'may_diverge'], name)
            self.assertEqual(list(summary['origins']), ['may_trap', 'may_diverge'], name)
            diverge = summary['origins']['may_diverge']
            self.assertEqual(diverge['call_chain'], names[index:])
            self.assertEqual((diverge['operation'], diverge['line'], diverge['column']), ('loop-may-diverge', 200, 2))
            self.assertEqual(summary['origins']['may_trap']['call_chain'], names[index:])
            expected = (['loop-may-diverge', 'operation-may-trap:binary'] if name == names[-1]
                        else ['callee:' + names[index + 1]])
            self.assertEqual(summary['reasons'], expected, name)
        # Flags found by one search still give each summary a chain of its own.
        first = report[names[0]]['origins']
        self.assertIsNot(first['may_trap']['call_chain'], first['may_diverge']['call_chain'])
        first['may_trap']['call_chain'].append('changed')
        self.assertEqual(first['may_diverge']['call_chain'], names)
        self.assertEqual(report[names[1]]['origins']['may_trap']['call_chain'], names[1:])

    def test_diamond_keeps_the_first_shortest_witness_of_each_flag(self):
        report = compute_function_effects(_diamond())
        self.assertEqual(list(report), ['base', 'left', 'right', 'top'])
        top = report['top']
        self.assertTrue(all(top[flag] for flag in _FLAGS))
        self.assertEqual(list(top['origins']), list(_FLAGS))
        # Both arms reach base at the same depth and the arm named first is kept.
        unknown = top['origins']['may_unknown']
        self.assertEqual(unknown['call_chain'], ['top', 'left', 'base'])
        self.assertEqual((unknown['operation'], unknown['line'], unknown['column']),
                         ('unknown-node:future_statement', 4, 4))
        self.assertEqual(top['origins']['may_foreign'], unknown)
        # The loop of right is nearer than the unknown node of base.
        diverge = top['origins']['may_diverge']
        self.assertEqual(diverge['call_chain'], ['top', 'right'])
        self.assertEqual((diverge['operation'], diverge['line'], diverge['column']), ('loop-may-diverge', 3, 2))
        self.assertEqual(report['right']['origins']['may_diverge']['call_chain'], ['right'])
        self.assertEqual(report['right']['origins']['may_unknown']['call_chain'], ['right', 'base'])
        self.assertEqual(report['left']['origins']['may_diverge']['call_chain'], ['left', 'base'])
        self.assertEqual(top['reasons'], ['callee:left', 'callee:right'])
        self.assertEqual(report['right']['reasons'], ['callee:base', 'loop-may-diverge'])
        self.assertEqual(report['base']['reasons'], ['unknown-node:future_statement'])

    def test_cycles_keep_their_witness_and_reasons(self):
        ir = _cycle()
        report = compute_function_effects(ir)
        chains = {name: summary['origins'].get('may_diverge', {}).get('call_chain')
                  for name, summary in report.items()}
        self.assertEqual(chains, {'a': ['a'], 'b': ['b', 'c', 'a'], 'c': ['c', 'a'], 'd': ['d', 'a'],
                                  'e': None, 'self': ['self']})
        witness = report['b']['origins']['may_diverge']
        self.assertEqual((witness['operation'], witness['line'], witness['column']), ('recursive-call-cycle', 1, 5))
        self.assertEqual(report['self']['origins']['may_diverge']['line'], 6)
        self.assertEqual({name: summary['reasons'] for name, summary in report.items()}, {
            'a': ['callee:b', 'recursive-call-cycle'],
            'b': ['callee:c', 'recursive-call-cycle'],
            'c': ['callee:a', 'recursive-call-cycle'],
            'd': ['callee:a', 'recursive-call-cycle'],
            'e': [],
            'self': ['callee:self', 'operation-may-trap:binary', 'recursive-call-cycle'],
        })
        for name in 'abcd':
            self.assertEqual([flag for flag in _FLAGS if report[name][flag]], ['may_diverge'], name)
        self.assertEqual([flag for flag in _FLAGS if report['self'][flag]], ['may_trap', 'may_diverge'])
        self.assertFalse(any(report['e'][flag] for flag in _FLAGS))
        self.assertEqual(report['e']['origins'], {})
        rooted = compute_function_effects(ir, roots={'b'})
        self.assertEqual(rooted['b']['origins']['may_diverge']['call_chain'], ['b', 'c', 'a'])
        self.assertEqual({name for name, summary in rooted.items() if summary['origins']}, {'b'})
        self.assertTrue(rooted['d']['may_diverge'])
        self.assertNotIn('origins', compute_function_effects(ir, origins=False)['a'])

    def test_flags_with_the_same_observers_share_one_search(self):
        at = _Token(1)
        seeds = {
            'one': ({'may_foreign': ('x', at), 'may_unknown': ('x', at), 'may_trap': ('y', at)}, set()),
            'two': ({'may_trap': ('y', at), 'may_other': ('z', at)}, set()),
            'three': ({'may_foreign': ('x', at), 'may_unknown': ('x', at)}, set()),
            'user': ({}, set()),
        }
        reverse = _callers({'one': {}, 'two': {'one': None}, 'three': {}, 'user': {'three': None, 'two': None}})
        searches = []
        original = function_effects._first_paths

        def counted(observers, callers):
            searches.append(tuple(observers))
            return original(observers, callers)
        function_effects._first_paths = counted
        try:
            first_paths = _path_finder(seeds, reverse, _FLAGS)
            found = {flag: first_paths(flag) for flag in _FLAGS}
            again = first_paths('may_trap')
        finally:
            function_effects._first_paths = original
        self.assertIs(found['may_foreign'], found['may_unknown'])
        self.assertIs(found['may_io'], found['may_allocate'])
        self.assertIs(again, found['may_trap'])
        self.assertEqual(sorted(searches), [(), ('one', 'three'), ('one', 'two')])
        expected = _scan_per_flag(seeds, reverse, _FLAGS)
        for flag in _FLAGS:
            self.assertEqual(list(found[flag].items()), list(expected(flag).items()), flag)
        self.assertEqual(list(found['may_unknown'].items()),
                         [('one', None), ('three', None), ('two', 'one'), ('user', 'three')])
        self.assertEqual(found['may_io'], {})


if __name__ == '__main__':
    unittest.main()
