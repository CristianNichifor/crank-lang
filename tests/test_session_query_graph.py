"""The retained dependency graph answers exactly what a fresh extraction does."""
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import textwrap
import unittest

from crank_lang.frontend.frontend import Fault, Node, Ty
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.incremental.checked_dependencies import checked_function_dependencies
from crank_lang.incremental.query_graph import QueryGraph, query_function_dependencies
from crank_lang.ir.ir import lower


ROOT = Path(__file__).resolve().parents[1]
CHAIN = '''
fn main()->i32 { return top(1) + lone(2) + even(4) }
fn top(n:i32)->i32 { return middle(n) + leaf(n) }
fn middle(n:i32)->i32 { return leaf(n) + 1 }
fn leaf(n:i32)->i32 { return n + 1 }
fn lone(n:i32)->i32 { return n * 2 }
fn even(n:i32)->i32 { if n == 0 { return 1 } return odd(n - 1) }
fn odd(n:i32)->i32 { if n == 0 { return 0 } return even(n - 1) }
'''


def compiled(path):
    _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(path)
    if diagnostics:
        raise AssertionError([item.message for item in diagnostics])
    return lower(checker, stable_bindings=True)


def every(name, function):
    return True


class QueryGraphTests(unittest.TestCase):
    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.path = Path(holder.name) / 'main.crk'

    def ir(self, text):
        self.path.write_text(text)
        return compiled(self.path)

    def query(self, ir, previous=None, select=every):
        """Query, and require the summaries and order of the full extraction."""
        summaries, graph = query_function_dependencies(ir, select=select, previous=previous)
        full = checked_function_dependencies(ir)
        self.assertEqual(list(summaries.items()), [
            (name, full[name]) for name, function in ir.functions.items() if select(name, function)])
        stats = graph.stats
        self.assertEqual(stats.unchanged + stats.changed, stats.demanded)
        self.assertEqual(stats.summaries_reused + stats.summaries_built, len(summaries))
        return summaries, graph

    def test_unchanged_program_keeps_every_summary(self):
        first, graph = self.query(self.ir(CHAIN))
        self.assertEqual((graph.stats.changed, graph.stats.dirty), (7, 7))
        second, again = self.query(self.ir(CHAIN), graph)
        self.assertEqual((again.stats.unchanged, again.stats.dirty, again.stats.summaries_reused),
                         (7, 0, 7))
        self.assertTrue(all(second[name] is first[name] for name in first))

    def test_edit_dirties_exactly_the_functions_that_reach_it(self):
        # Edits keep the line and width, so no other location revision moves.
        cases = {'n + 1 }': {'leaf', 'middle', 'top', 'main'},
                 'n * 2 }': {'lone', 'main'},
                 'return 0 }': {'odd', 'even', 'main'}}
        for old, dirty in cases.items():
            with self.subTest(edit=old):
                first, graph = self.query(self.ir(CHAIN))
                self.assertEqual(CHAIN.count(old), 1)
                second, edited = self.query(self.ir(CHAIN.replace(old, old[:-3] + '7 }')), graph)
                self.assertEqual({name for name in second if second[name] is not first[name]}, dirty)
                self.assertEqual((edited.stats.changed, edited.stats.dirty), (1, len(dirty)))

    def test_added_removed_and_redirected_callees(self):
        _, graph = self.query(self.ir(CHAIN))
        added = CHAIN.replace('return n * 2 }', 'return nw(n) }') + 'fn nw(n:i32)->i32 { return n }\n'
        _, graph = self.query(self.ir(added), graph)
        self.assertEqual(graph.stats.changed, 2)
        _, graph = self.query(self.ir(CHAIN), graph)
        self.assertEqual(graph.stats.dropped, 1)
        self.assertNotIn('nw', graph.nodes)

    def test_only_reached_functions_are_demanded(self):
        ir = self.ir(CHAIN)
        _, graph = self.query(ir, select=lambda name, _: name == 'middle')
        self.assertEqual(set(graph.nodes), {'middle', 'leaf'})
        # A retained node without a summary still gets one when it is selected.
        summaries, wider = self.query(ir, graph, select=lambda name, _: name in {'leaf', 'lone'})
        self.assertEqual(set(summaries), {'leaf', 'lone'})
        self.assertEqual((wider.stats.unchanged, wider.stats.changed), (1, 1))
        _, empty = self.query(ir, wider, select=lambda name, _: False)
        self.assertEqual((empty.nodes, empty.stats.demanded, empty.stats.dropped), ({}, 0, 2))

    def test_facts_that_change_without_a_source_change_are_seen(self):
        """An allocator in one body gives every function its owner effects."""
        extra = '\nfn unrelated() { %s }\n'
        plain, graph = self.query(self.ir(CHAIN + extra % 'let x = 1'))
        self.assertNotIn('owner_effects', [fact[1] for fact in plain['leaf'].checked_facts])
        effects, _ = self.query(self.ir(CHAIN + extra % 'mut heap = system_allocator()'), graph)
        self.assertEqual(effects['leaf'].source_body_sha256, plain['leaf'].source_body_sha256)
        self.assertIn('owner_effects', [fact[1] for fact in effects['leaf'].checked_facts])

    def test_a_tampered_body_is_never_answered_from_the_graph(self):
        _, graph = self.query(self.ir(CHAIN))
        changes = {
            'live set': lambda fn: fn.children[0].attrs.__setitem__('live_before', []),
            'callee': lambda fn: next(node for node in self.nodes(fn) if node.kind == 'call')
            .attrs.__setitem__('callee', 'lone'),
            'type': lambda fn: fn.children[0].attrs.__setitem__('type', Ty('Unknown')),
            'binding list': lambda fn: fn.children[0].attrs.__setitem__('origins', [10 ** 30]),
        }
        for label, change in changes.items():
            with self.subTest(change=label):
                ir = self.ir(CHAIN)
                change(ir.functions['middle'])
                _, tampered = self.query(ir, graph)
                # Its callers are top and main.
                self.assertEqual(tampered.stats.dirty, 3)

    @staticmethod
    def nodes(function):
        pending, found = [function], []
        while pending:
            value = pending.pop()
            if type(value) is Node:
                found.append(value)
                pending.extend(value.children)
                pending.extend(value.attrs.values())
            elif type(value) in (list, tuple):
                pending.extend(value)
        return found

    def test_binding_records_and_identities_are_part_of_the_query(self):
        _, graph = self.query(self.ir(CHAIN))
        ir = self.ir(CHAIN)
        next(info for info in ir.binding_info.values()
             if info['function_instance_id'] == ir.functions['leaf'].attrs['function_instance_id']
             )['mutable'] = True
        _, changed = self.query(ir, graph)
        self.assertEqual(changed.stats.changed, 1)
        # An identity shared with a function nobody reaches is still ambiguous.
        ir = self.ir(CHAIN)
        ir.functions['lone'].attrs.update({
            key: value for key, value in ir.functions['leaf'].attrs.items()
            if key.startswith('source_') or key == 'function_instance_id'})
        summaries, shared = self.query(ir, graph, select=lambda name, _: name == 'middle')
        self.assertTrue(summaries['middle'].whole_program_fallback)
        self.assertNotIn('leaf', shared.nodes)
        # Neither missing metadata nor an unhashable identity is retained.
        for value in (None, [], ([], ())):
            ir = self.ir(CHAIN)
            ir.functions['leaf'].attrs['function_instance_id'] = value
            summaries, broken = self.query(ir, graph)
            self.assertTrue(summaries['top'].whole_program_fallback)
            self.assertEqual(set(broken.nodes), {'lone', 'even', 'odd'})

    def test_graph_keeps_no_mutable_compiler_object(self):
        _, graph = self.query(self.ir(CHAIN))
        self.assertIs(type(graph), QueryGraph)
        for node in graph.nodes.values():
            pending = [getattr(node, name) for name in type(node).__slots__]
            while pending:
                value = pending.pop()
                self.assertNotIsInstance(value, (Node, dict, list, set))
                if type(value) in (tuple, frozenset):
                    pending.extend(value)
                elif hasattr(type(value), '__slots__') and hasattr(value, '__dataclass_fields__'):
                    pending.extend(getattr(value, name) for name in value.__dataclass_fields__)

    def test_corpus_matches_full_extraction_cold_and_retained(self):
        rng, checked, reused = random.Random(299), 0, 0
        for path in sorted((ROOT / 'tests/pass').glob('*.crk'))[::9]:
            try:
                first, second = compiled(path), compiled(path)
            except (AssertionError, Fault, RuntimeError):
                continue  # Not a program this loader lowers with stable bindings.
            with self.subTest(path=path.name):
                _, graph = self.query(first)
                _, again = self.query(second, graph)
                self.assertEqual(again.stats.unchanged, len(graph.nodes))
                names = set(rng.sample(list(second.functions), (len(second.functions) + 1) // 2))
                self.query(second, again, select=lambda name, _: name in names)
                checked += 1
                reused += again.stats.unchanged
        self.assertGreater(checked, 25)
        self.assertGreater(reused, 100)


SESSION = '''
    from crank_lang.incremental.incremental_functions import FunctionReuseSession
    from crank_lang.incremental import semantic_dependencies
    from crank_lang.backends.c.emitted_c import CEmissionSession
    from crank_lang.backends.c.backend import CBackend
    from crank_lang.frontend.frontend import Fault
    from crank_lang.frontend.modules import ModuleLoader
    from crank_lang.ir.ir import lower
    from tools.bench.benchmark_semantic_session import canonical_ir_sha256
    from unittest.mock import patch

    main = root / 'main.crk'
    MAIN = ('fn same(comptime T:Type, value:T)->T { return value }\\n'
            'fn one(n:i32)->i32 { return same(i32, n) + 1 }\\n'
            'fn two(n:i32)->i32 { let a = n * 2 return a }\\n'
            'fn main()->i32 { return one(1) + two(2) }\\n')

    def fresh():
        _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(main)
        assert not diagnostics, diagnostics
        return lower(checker, stable_bindings=True)

    def c_output(ir):
        backend = CBackend(ir, profile='hosted')
        source, manifest = backend.generate()
        return (source, manifest, backend.native_header, dict(backend.native_modules),
                backend.native_entry)
'''


class SessionGraphTests(unittest.TestCase):
    def client(self, body):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'client.py'
            script.write_text('from pathlib import Path\nroot = Path(__file__).parent\n'
                              + textwrap.dedent(SESSION) + textwrap.dedent(body))
            result = subprocess.run(
                [sys.executable, '-I', '-S',
                 str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'), str(script)],
                capture_output=True, text=True, timeout=180)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_function_session_edits_errors_clear_and_close(self):
        self.client('''
            def compile():
                result = session.compile(main)
                assert canonical_ir_sha256(result.ir) == canonical_ir_sha256(fresh())
                return result, session.query_stats

            session = FunctionReuseSession()
            assert session.query_stats is None
            main.write_text(MAIN)
            _, cold = compile()
            assert cold.unchanged == 0 and cold.changed == cold.demanded > 2, cold
            warm, stats = compile()
            assert stats.changed == stats.dirty == stats.summaries_built == 0, stats
            assert warm.snapshot_hits == warm.eligible_functions, warm
            main.write_text(MAIN.replace('n * 2', 'n * 3'))
            edited, stats = compile()
            assert stats.changed == stats.dirty == 1, stats
            assert edited.snapshot_hits == edited.eligible_functions - 1

            # A checker error, an ownership error and a source that changes
            # during the request each leave entries and graph as they were.
            entries, graph = session._entries, session._entries.graph
            for bad in (MAIN.replace('return a', 'return true'),
                        MAIN + 'fn use(b:Buffer(u8)) {}\\nfn bad(b:Buffer(u8)) { use(move b) use(move b) }\\n'):
                main.write_text(bad)
                try:
                    session.compile(main)
                except Fault:
                    pass
                else:
                    raise AssertionError('accepted')
                assert session._entries is entries and entries.graph is graph
            main.write_text(MAIN)
            from crank_lang.incremental import query_graph
            query = query_graph.query_function_dependencies
            def racing(*args, **kwargs):
                result = query(*args, **kwargs)
                main.write_text(MAIN + '// late\\\\n')
                return result
            with patch.object(query_graph, 'query_function_dependencies', racing):
                try:
                    session.compile(main)
                except semantic_dependencies.DependencyChanged:
                    pass
                else:
                    raise AssertionError('published a changed source')
            assert session._entries is entries and entries.graph is graph
            main.write_text(MAIN.replace('n * 2', 'n * 3'))
            assert compile()[1].dirty == 0

            session.clear()
            assert session.query_stats is None and entries.graph is graph or not entries
            assert compile()[1].unchanged == 0
            held = session._entries
            session.close()
            assert session.query_stats is None and held.graph is None and not held
        ''')

    def test_emission_session_publishes_the_graph_with_its_entries(self):
        self.client('''
            def emit():
                got = session.emit(main)
                assert (got.source, got.manifest, got.native_header, dict(got.native_modules),
                        got.native_entry) == c_output(fresh())
                return session._functions.query_stats

            session = CEmissionSession(reuse_unchanged_bundle=False)
            main.write_text(MAIN)
            assert emit().unchanged == 0
            emit()
            assert emit().dirty == 0
            main.write_text(MAIN.replace('n * 2', 'n * 3'))
            assert emit().dirty == 1
            # Staging succeeds and the backend fails: nothing is published.
            entries, graph = session._functions._entries, session._functions._entries.graph
            main.write_text(MAIN)
            with patch.object(CBackend, 'generate', side_effect=RuntimeError('stop')):
                try:
                    session.emit(main)
                except RuntimeError:
                    pass
                else:
                    raise AssertionError('emitted')
            assert session._functions._entries is entries and entries.graph is graph
            assert emit().dirty == 1
            session.close()
            assert session._functions.query_stats is None
        ''')


if __name__ == '__main__':
    unittest.main()
