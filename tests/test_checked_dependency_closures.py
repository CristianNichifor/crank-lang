"""Condensed transitive closures equal per-caller reachability walks."""
from pathlib import Path
import random
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.incremental import checked_dependencies as dependencies
from crank_lang.incremental.checked_dependencies import checked_function_dependencies
from crank_lang.ir.ir import lower
from crank_lang.frontend.modules import ModuleLoader
from tests.test_checked_dependency_walk import _reference_nodes


def _reference_closures(direct_names, wanted):
    """The per-caller walk used before component condensation."""
    result = {}
    for name in wanted:
        reached, pending, visited = set(), list(direct_names[name]), {name}
        while pending:
            target = pending.pop()
            if target in visited:
                continue
            visited.add(target)
            reached.add(target)
            pending.extend(direct_names.get(target, ()))
        result[name] = sorted(reached)
    return result


def _reference_walk(function):
    return (tuple(_reference_nodes(function)),
            {ty.name for ty in dependencies._iter_types(function)})


def _random_graph(rng):
    count = rng.randint(1, 40)
    names = [rng.choice(('f', 'g', 'a1', 'a10', 'B')) + str(index) for index in range(count)]
    density = rng.choice((0.0, 0.05, 0.15, 0.4))
    graph = {}
    for name in names:
        targets = [target for target in names if rng.random() < density]
        if rng.random() < 0.2:
            targets.append(name)  # self-recursion
        rng.shuffle(targets)
        graph[name] = tuple(dict.fromkeys(targets))
    if count > 3 and rng.random() < 0.5:
        # Force one larger cycle so multi-member components always occur.
        cycle = rng.sample(names, rng.randint(2, count))
        for source, target in zip(cycle, cycle[1:] + cycle[:1]):
            if target not in graph[source]:
                graph[source] += (target,)
    order = list(graph)
    rng.shuffle(order)
    return {name: graph[name] for name in order}


class TransitiveClosureTests(unittest.TestCase):
    def test_randomized_graphs_with_cycles_match_reference(self):
        rng = random.Random(0x5CC)
        for case in range(400):
            graph = _random_graph(rng)
            names = list(graph)
            wanted = rng.sample(names, rng.randint(0, len(names)))
            with self.subTest(case=case):
                self.assertEqual(dependencies._transitive_closures(graph, wanted),
                                 _reference_closures(graph, wanted))

    def test_self_and_mutual_recursion_exclude_only_the_caller(self):
        graph = {'self': ('self',), 'a': ('b',), 'b': ('a', 'leaf'), 'leaf': (),
                 'entry': ('a',)}
        self.assertEqual(dependencies._transitive_closures(graph, list(graph)), {
            'self': [], 'a': ['b', 'leaf'], 'b': ['a', 'leaf'], 'leaf': [],
            'entry': ['a', 'b', 'leaf']})

    def test_long_chains_and_cycles_need_no_recursion(self):
        count = 6000
        for cyclic in (False, True):
            graph = {f'n{index:05}': (f'n{index + 1:05}',) for index in range(count - 1)}
            graph[f'n{count - 1:05}'] = ('n00000',) if cyclic else ()
            closures = dependencies._transitive_closures(graph, ['n00000', f'n{count - 1:05}'])
            self.assertEqual(len(closures['n00000']), count - 1)
            self.assertEqual(closures['n00000'], sorted(closures['n00000']))
            self.assertEqual(len(closures[f'n{count - 1:05}']), count - 1 if cyclic else 0)


class SummaryEquivalenceTests(unittest.TestCase):
    def assert_reference_summaries(self, path):
        _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(path)
        self.assertEqual(diagnostics, [], [item.message for item in diagnostics])
        ir = lower(checker, stable_bindings=True)
        actual = checked_function_dependencies(ir)
        names = list(ir.functions)
        selected = set(names[::2])
        subset = dependencies._checked_function_dependencies(
            ir, select=lambda name, _: name in selected)
        with patch.object(dependencies, '_transitive_closures', _reference_closures), \
                patch.object(dependencies, '_walk_function', _reference_walk):
            expected = checked_function_dependencies(ir)
            expected_subset = dependencies._checked_function_dependencies(
                ir, select=lambda name, _: name in selected)
        self.assertEqual(list(actual.items()), list(expected.items()))
        self.assertEqual(list(subset.items()), list(expected_subset.items()))
        return actual

    def test_connected_workload_matches_reference_summaries(self):
        from tools.bench import benchmark_scalability as scaling
        with tempfile.TemporaryDirectory() as directory:
            workload = scaling.generate_workload(Path(directory), 'equivalence', lines=600)
            summaries = self.assert_reference_summaries(workload.source)
        self.assertTrue(any(summary.transitive_callees for summary in summaries.values()))

    def test_recursive_program_matches_reference_summaries(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'main.crk'
            path.write_text('''
                fn main()->i32 { return even(4) + chain_a(1) + self_loop(3) }
                fn even(n:i32)->i32 { if n == 0 { return 1 } return odd(n - 1) }
                fn odd(n:i32)->i32 { if n == 0 { return 0 } return even(n - 1) }
                fn chain_a(n:i32)->i32 { return chain_b(n) }
                fn chain_b(n:i32)->i32 { if n > 0 { return chain_c(n - 1) } return leaf(n) }
                fn chain_c(n:i32)->i32 { return chain_a(n) + leaf(n) }
                fn self_loop(n:i32)->i32 { if n > 0 { return self_loop(n - 1) } return leaf(n) }
                fn leaf(n:i32)->i32 { return n + 1 }
            ''')
            summaries = self.assert_reference_summaries(path)
        self.assertEqual(len(summaries['self_loop'].transitive_callees), 1)
        self.assertEqual(len(summaries['chain_a'].transitive_callees), 3)
        self.assertEqual(len(summaries['main'].transitive_callees), 7)


if __name__ == '__main__':
    unittest.main()
