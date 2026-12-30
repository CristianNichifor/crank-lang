"""Small edits should only build dependency closures that the request needs."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Node
from crank_lang.incremental import query_graph
from crank_lang.incremental.checked_dependencies import checked_function_dependencies
from crank_lang.incremental.query_graph import DeclarationEnvironments, query_function_dependencies


def program(edges):
    functions = {}
    for name, calls in edges.items():
        source = (name, 'module', 'fn', name)
        functions[name] = Node('fn', None, name, [
            Node('call', None, attrs={'callee': callee}) for callee in calls
        ], {
            'source_declaration_id': source, 'function_instance_id': (source, ()),
            'source_signature_sha256': 'a' * 64, 'source_body_sha256': 'b' * 64,
            'source_location_sha256': 'c' * 64,
        })
    return SimpleNamespace(functions=functions, native_providers={}, binding_info={},
                           records={}, contexts={}, foreign_functions={})


def environment(names, imports, edit=None, bundled=()):
    return DeclarationEnvironments(
        tuple((name, int(name == edit)) for name in names), imports,
        dict.fromkeys(names, ''), 'entry', bundled=bundled)


def key(module, name='f'):
    return ((module, 'module', 'fn', 'f'), ()), name


class IncrementalGraphScaleTests(unittest.TestCase):
    def test_partial_rebuild_indexes_only_reachable_names(self):
        # The unchanged arm includes a cycle. Both arms share the same leaf.
        edges = {'entry': ('right', 'left'), 'right': ('loop', 'leaf'),
                 'loop': ('right',), 'left': ('leaf',), 'leaf': ()}
        ir = program({**edges, **{f'aside{i}': () for i in range(64)}})

        def query(previous=None):
            summaries, graph = query_function_dependencies(ir, select=lambda *_: True, previous=previous)
            self.assertEqual(list(summaries.items()), list(checked_function_dependencies(ir).items()))
            return graph

        first = query()
        with patch.object(query_graph, '_transitive_closures', wraps=query_graph._transitive_closures) as closures:
            warm = query(first)
            closures.assert_not_called()
            ir.functions['left'].attrs['source_body_sha256'] = 'd' * 64
            edited = query(warm)
            self.assertEqual(edited.stats.summaries_built, 2)
            closures.assert_called_once()
            self.assertEqual(closures.call_args.args, (edges, ['entry', 'left']))
            # Missing identity breaks the resolved edge and propagates fallback.
            del ir.functions['leaf'].attrs['function_instance_id']
            incomplete = query(edited)
            self.assertEqual(incomplete.stats.dirty, len(edges))
            self.assertEqual(set(incomplete.nodes), set(ir.functions) - set(edges))

    def test_single_summary_of_a_deep_cycle_needs_no_bitsets(self):
        names = [f'f{i}' for i in range(1100)]
        edges = {name: (names[i - 1],) for i, name in enumerate(names)}
        ir = program(edges)
        with patch.object(query_graph, '_transitive_closures', side_effect=AssertionError):
            summaries, graph = query_function_dependencies(ir, select=lambda name, _: name == 'f0')
        self.assertEqual(graph.stats.demanded, len(names))
        self.assertEqual([ref.function_instance_id[0][0] for ref in summaries['f0'].transitive_callees],
                         sorted(names[1:]))

    def test_deep_diamonds_do_not_materialize_per_module_environments(self):
        names = ['entry', 'aside']
        imports = [('entry', 'aside')]
        parent = 'entry'
        for i in range(550):
            left, right, child = f'l{i}', f'r{i}', f'c{i}'
            names.extend((left, right, child))
            imports.extend(((parent, left), (parent, right), (left, child), (right, child)))
            parent = child
        before = environment(names, imports)
        after = environment(names, imports, edit=parent)
        keys = frozenset(map(key, names))
        with patch.object(DeclarationEnvironments, 'of', side_effect=AssertionError):
            self.assertEqual(after.carried((before, keys)), {key('aside')})

    def test_reverse_invalidation_matches_row_comparison(self):
        names = ('entry', 'a', 'b', 'c', 'd')
        imports = [('entry', 'a'), ('entry', 'b'), ('a', 'c'), ('b', 'c'), ('c', 'd')]
        keys = frozenset([*map(key, names), key('a', 'm1__f'), key('a', 'm1__f__copy'),
                          key('b', 'm1__f'), key('unknown')])
        for bundled in ((), ('b',)):
            before = environment(names, imports, bundled=bundled)
            for edges in (imports, imports + [('d', 'a')], imports[:2] + imports[3:], imports[1:]):
                for edit in (None, *names):
                    after = environment(names, edges, edit, bundled)
                    expected = {k for k in keys if before.of(k) == after.of(k)}
                    self.assertEqual(after.carried((before, keys)), expected)
                    self.assertEqual(before.carried((after, keys)), expected)


if __name__ == '__main__':
    unittest.main()
