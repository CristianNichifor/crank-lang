"""Structural checked-function dependency summary regressions."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from crank_lang.incremental import checked_dependencies
from crank_lang.incremental.checked_dependencies import checked_function_dependencies
from crank_lang.ir.ir import lower
from crank_lang.frontend.modules import ModuleLoader


class CheckedDependencyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'main.crk'

    def summaries(self, source):
        self.path.write_text(source)
        loader = ModuleLoader(stable_identities=True)
        _, checker, diagnostics, _ = loader.load(self.path)
        self.assertEqual(diagnostics, [], [item.message for item in diagnostics])
        ir = lower(checker, stable_bindings=True)
        return ir, checked_function_dependencies(ir)

    def test_direct_transitive_dependencies_and_pure_leaf_identity(self):
        _, summaries = self.summaries('''
            fn main()->i32 { return caller(4) }
            fn caller(value:i32)->i32 { return callee(value) }
            fn callee(value:i32)->i32 { return value + 1 }
            fn leaf(value:i32)->i32 { return value + 2 }
        ''')
        caller = summaries['caller']
        self.assertFalse(caller.whole_program_fallback, caller.fallback_reasons)
        self.assertEqual(len(caller.direct_callees), 1)
        self.assertEqual(caller.direct_callees[0].function_instance_id,
                         summaries['callee'].function_instance_id)
        self.assertEqual(tuple(ref.function_instance_id for ref in caller.transitive_callees),
                         (summaries['callee'].function_instance_id,))
        self.assertFalse(summaries['leaf'].whole_program_fallback,
                         summaries['leaf'].fallback_reasons)
        self.assertEqual(summaries['leaf'].direct_callees, ())

    def test_embedder_region_is_a_checked_binding_fact(self):
        # resource_profile accepts an arena_from_address region as fixed backing
        # through this fact, so a reused summary must carry it.
        _, summaries = self.summaries('''import "base:mem"

error Error { include mem.ArenaError }

            fn remaining(base:usize)->Error!usize {
                unsafe {
                    mut region = try arena_from_address(base, 64)
                    return arena_remaining(mut region)
                }
            }
            fn main()->i32 { let left = remaining(4096) catch 0
                return left as i32 }
        ''')
        summary = summaries['remaining']
        self.assertFalse(summary.whole_program_fallback, summary.fallback_reasons)
        bindings = dict(fact[0:2] for fact in summary.checked_facts if fact[0] == 'bindings')['bindings']
        self.assertTrue(any(('arena_device_region', True) in entry for _, entry in bindings), bindings)

    def test_callee_layout_generic_constraint_and_effect_changes_invalidate_dependents(self):
        source = '''
            fn independent()->i32 { return 7 }
            type Pair { first:i32, second:i32 }
            enum State { Ready, Done }
            fn caller(value:i32)->i32 { return callee(value) }
            fn callee(value:i32)->i32 { return value + 1 }
            fn layout_reader(pair:Pair)->i32 { return pair.first }
            fn enum_reader(state:State)->i32 {
                match state { State.Ready { return 1 } State.Done { return 2 } }
            }
            fn bounded(comptime N:usize, value:i32)->i32 where N<=8 { return value + N as i32 }
            fn generic_user()->i32 { return bounded(4,2) }
            fn main()->i32 { return caller(1)+layout_reader(Pair{first:1,second:2})+generic_user()+independent() }
        '''
        ir, base = self.summaries(source)
        self.assertFalse(base['caller'].whole_program_fallback, base['caller'].fallback_reasons)
        self.assertEqual(len(base['layout_reader'].record_layouts), 1)
        self.assertEqual(len(base['enum_reader'].record_layouts), 1)
        generic_ref = base['generic_user'].direct_callees[0]
        self.assertIsNotNone(generic_ref.generic_source)

        changed_body_source = source.replace('return value + 1', 'return value + 2')
        _, changed_body = self.summaries(changed_body_source)
        self.assertNotEqual(base['caller'], changed_body['caller'])
        self.assertEqual(base['independent'], changed_body['independent'])

        changed_layout_source = source.replace('second:i32', 'second:i64')
        _, changed_layout = self.summaries(changed_layout_source)
        self.assertNotEqual(base['layout_reader'], changed_layout['layout_reader'])
        self.assertEqual(base['independent'], changed_layout['independent'])

        changed_constraint_source = source.replace('N<=8', 'N<=9')
        _, changed_constraint = self.summaries(changed_constraint_source)
        self.assertNotEqual(base['generic_user'], changed_constraint['generic_user'])
        self.assertEqual(base['independent'], changed_constraint['independent'])

        ir.functions['callee'].attrs['allocator_effects'] = {
            'checked': True, 'allocates_from': [{'kind': 'parameter', 'index': 0}],
            'constructs': ['Buffer(u8)'],
        }
        changed_effect = checked_function_dependencies(ir)
        self.assertNotEqual(base['caller'], changed_effect['caller'])
        self.assertEqual(base['independent'], changed_effect['independent'])

    def test_replaced_arena_roots_are_checked_facts(self):
        # Semantic reuse must see where a field replacement destroys
        # Arena-backed storage, or a stale summary could hide the check.
        from test_owned_elements import ARENA_FIELD_REPLACE
        _, summaries = self.summaries(ARENA_FIELD_REPLACE)
        run = summaries['run']
        self.assertFalse(run.whole_program_fallback, run.fallback_reasons)
        keys = {key for fact in run.checked_facts if fact[0] == 'node' for key, _ in fact[2]}
        self.assertIn('replaced_arena_roots', keys)

    def test_missing_or_ambiguous_stable_metadata_fails_closed(self):
        ir, summaries = self.summaries('fn main()->i32{return 1}')
        self.assertFalse(summaries['main'].whole_program_fallback)
        ir.functions['main'].attrs['source_declaration_id'] = None
        fallback = checked_function_dependencies(ir)['main']
        self.assertTrue(fallback.whole_program_fallback)
        self.assertIn('function lacks stable source/instance metadata', fallback.fallback_reasons)

    def test_nested_record_layouts_are_transitive_and_missing_descendants_fallback(self):
        source = '''
            type Inner { value:i32 }
            type Outer { child:Inner }
            fn read(value:Outer)->i32 { return value.child.value as i32 }
            fn main()->i32 { return read(Outer{child:Inner{value:3}}) }
        '''
        _, base = self.summaries(source)
        read_layouts = base['read'].record_layouts
        self.assertEqual({layout.source_declaration_id[3] for layout in read_layouts},
                         {'Inner', 'Outer'})
        _, changed = self.summaries(source.replace('value:i32', 'value:i64'))
        self.assertNotEqual(base['read'], changed['read'])

        ir, _ = self.summaries(source)
        inner_id = next(layout.source_declaration_id for layout in read_layouts
                        if layout.source_declaration_id[3] == 'Inner')
        inner = next(node for node in ir.records.values()
                     if node.attrs.get('source_declaration_id') == inner_id)
        inner.attrs.pop('source_declaration_id')
        fallback = checked_function_dependencies(ir)['read']
        self.assertTrue(fallback.whole_program_fallback)

    def test_binding_info_is_indexed_once_not_rescanned_per_function(self):
        source = '\n'.join(
            [f'fn f{index}(value:i32)->i32 {{ return value + {index} }}'
             for index in range(32)]
            + ['fn main()->i32 { return f0(1) }']
        )
        ir, _ = self.summaries(source)
        class CountingBindingInfo(dict):
            scans = 0
            def items(self):
                self.scans += 1
                return super().items()
        counted = CountingBindingInfo(ir.binding_info)
        ir.binding_info = counted
        checked_function_dependencies(ir)
        self.assertLessEqual(counted.scans, 1)

    def test_function_refs_are_constructed_once_per_target(self):
        fan_in = 24
        branches = [f'b{i}' for i in range(fan_in)]
        source = '\n'.join(
            ['fn leaf(value:i32)->i32 { return value + 1 }']
            + [f'fn {name}(value:i32)->i32 {{ return leaf(value) }}'
               for name in branches]
            + ['fn root(value:i32)->i32 { return ' + '+'.join(
                f'{name}(value)' for name in branches) + ' }',
               'fn main()->i32 { return root(1) }']
        )
        ir, _ = self.summaries(source)
        expected = checked_function_dependencies(ir)
        original = checked_dependencies.FunctionDependencyRef

        def summarize_with_count():
            constructions = []

            def count_construction(*args, **kwargs):
                constructions.append(1)
                return original(*args, **kwargs)

            with patch.object(checked_dependencies, 'FunctionDependencyRef', count_construction):
                summaries = checked_function_dependencies(ir)
            return summaries, len(constructions)

        actual, count = summarize_with_count()

        self.assertEqual(actual, expected)
        # main is not a callee; every other function has one canonical ref,
        # reused across direct and transitive tuples and across diamond arms.
        self.assertEqual(count, len(ir.functions) - 1)
        self.assertIs(actual[branches[0]].direct_callees[0],
                      actual[branches[-1]].direct_callees[0])
        leaf_ref = actual[branches[0]].direct_callees[0]
        self.assertIn(leaf_ref, actual['root'].transitive_callees)

        # A fresh extraction rebuilds refs and carries a changed callee digest
        # through every caller's transitive summary.
        ir.functions['leaf'].attrs['source_body_sha256'] = 'f' * 64
        changed, changed_count = summarize_with_count()
        self.assertEqual(changed_count, count)
        self.assertNotEqual(changed['root'], actual['root'])
        self.assertIsNot(changed[branches[0]].direct_callees[0], leaf_ref)

    def test_record_edges_are_shared_only_within_one_summary_request(self):
        from crank_lang.frontend.frontend import Ty
        source = """
            type Leaf { value:i32 }
            enum Branch { Empty, Data([2]Leaf) }
            type Outer { branch:Branch }
            type Unused { value:i32 }
            context C { value:i32 }
            fn independent()->i32 { return 7 }
        """ + '\n'.join(f'fn read{i}(value:Outer)->i32 {{ return {i} }}' for i in range(24))
        ir, baseline = self.summaries(source)
        original = checked_dependencies._record_layout_edges

        def extract():
            with patch.object(checked_dependencies, '_record_layout_edges', wraps=original) as scan:
                result = checked_function_dependencies(ir)
            names = [call.args[1] for call in scan.call_args_list]
            self.assertEqual(len(names), len(set(names)))
            self.assertNotIn('Unused', names)
            return result, set(names)

        actual, scanned = extract()
        self.assertEqual(actual, baseline)
        self.assertEqual(scanned, {'Leaf', 'Branch', 'Outer'})
        self.assertEqual({layout.source_declaration_id[3] for layout in actual['read0'].record_layouts},
                         {'Leaf', 'Branch', 'Outer'})
        leaf = ir.records['Leaf']
        leaf.children[0].attrs['type'] = Ty('i64')
        changed, scanned = extract()
        self.assertEqual(scanned, {'Leaf', 'Branch', 'Outer'})
        self.assertNotEqual(changed['read0'], actual['read0'])
        self.assertEqual(changed['independent'], actual['independent'])

        ir.contexts['ContextOnly'] = ir.contexts['C']
        for field_type, reason in ((Ty('Missing'), 'unresolved descendant layout'),
                                   (Ty('ContextOnly'), 'context layout dependency')):
            leaf.children[0].attrs['type'] = field_type
            changed, _ = extract()
            for i in range(24):
                self.assertEqual(changed[f'read{i}'].fallback_reasons, (reason,))
            self.assertEqual(changed['independent'], actual['independent'])

        # An incomplete layout stops at its declaration; cached field edges
        # from a previous request must not leak into this extraction.
        leaf.attrs.pop('source_declaration_id')
        changed, scanned = extract()
        self.assertEqual(scanned, {'Branch', 'Outer'})
        self.assertEqual(changed['read0'].fallback_reasons,
                         ('missing stable record layout identity',))

    def test_incomplete_dependency_propagates_independent_of_declaration_order(self):
        ir, _ = self.summaries('''
            fn top()->i32 { return middle() }
            fn middle()->i32 { return bottom() }
            fn bottom()->i32 { return leaf() }
            fn leaf()->i32 { return 1 }
            fn main()->i32 { return top() }
        ''')
        bottom_call = next(node for node in _walk(ir.functions['bottom']) if node.kind == 'call')
        bottom_call.attrs['callee'] = 'unregistered'
        summaries = checked_function_dependencies(ir)
        for name in ('bottom', 'middle', 'top', 'main'):
            self.assertTrue(summaries[name].whole_program_fallback, name)

    def test_fallback_worklist_visits_long_chains_without_repeated_scans(self):
        count = 2048
        reason = 'callee has incomplete checked dependencies'

        class CountedFallback(dict):
            reads = 0

            def __getitem__(self, name):
                self.reads += 1
                return super().__getitem__(name)

        for order in (range(count), reversed(range(count))):
            edges = {name: (name + 1,) if name + 1 < count else () for name in order}
            fallback = CountedFallback((name, set()) for name in edges)
            fallback[count - 1] = {'leaf reason'}
            fallback[count // 2] = {'additional seed'}
            checked_dependencies._propagate_incomplete_dependencies(edges, fallback)
            self.assertEqual(fallback.reads, count - 1)
            for name in range(count - 1):
                expected = {reason, 'additional seed'} if name == count // 2 else {reason}
                self.assertEqual(fallback[name], expected)
            self.assertEqual(fallback[count - 1], {'leaf reason'})

    def test_fallback_diamonds_cycles_and_ambiguous_dependencies_keep_exact_summaries(self):
        ir, _ = self.summaries('''
            fn root()->i32 { return right() + left() + right() }
            fn left()->i32 { return terminal() }
            fn right()->i32 { return terminal() }
            fn terminal()->i32 { return value() }
            fn value()->i32 { return 1 }
            fn loop_a()->i32 { if root() > 0 { return 1 } return loop_b() }
            fn loop_b()->i32 { return loop_a() + root() }
            fn clean_a()->i32 { if 2 > 1 { return 1 } return clean_b() }
            fn clean_b()->i32 { return clean_a() }
            fn missing_caller()->i32 { return missing_id() }
            fn missing_id()->i32 { return 1 }
            fn duplicate_caller()->i32 { return duplicate_b() }
            fn duplicate_a()->i32 { return 1 }
            fn duplicate_b()->i32 { return 2 }
        ''')
        terminal_call = next(node for node in _walk(ir.functions['terminal']) if node.kind == 'call')
        terminal_call.attrs['callee'] = 'unregistered'
        ir.functions['missing_id'].attrs.pop('function_instance_id')
        for attr in ('source_declaration_id', 'function_instance_id'):
            ir.functions['duplicate_b'].attrs[attr] = ir.functions['duplicate_a'].attrs[attr]

        summaries = checked_function_dependencies(ir)
        incomplete = ('callee has incomplete checked dependencies',)
        duplicate = ('duplicate function instance identity',)
        expected_reasons = {
            **dict.fromkeys(('root', 'left', 'right', 'loop_a', 'loop_b', 'duplicate_caller'), incomplete),
            'terminal': ('unresolved call target: unregistered',),
            'missing_caller': ('callee lacks stable function identity',),
            'missing_id': ('function lacks stable source/instance metadata',),
            'duplicate_a': duplicate,
            'duplicate_b': duplicate,
        }
        for name, summary in summaries.items():
            self.assertEqual(summary.fallback_reasons, expected_reasons.get(name, ()), name)
            self.assertEqual(summary.whole_program_fallback, name in expected_reasons, name)

        right_ref, left_ref = summaries['root'].direct_callees
        terminal_ref, = summaries['right'].direct_callees
        self.assertEqual((right_ref.function_instance_id, left_ref.function_instance_id),
                         tuple(summaries[name].function_instance_id for name in ('right', 'left')))
        self.assertEqual(summaries['root'].transitive_callees, (left_ref, right_ref, terminal_ref))
        self.assertEqual(summaries['terminal'].direct_callees, ())
        self.assertEqual(summaries['missing_caller'].transitive_callees, ())
        self.assertEqual(summaries['clean_a'].transitive_callees, summaries['clean_a'].direct_callees)

        # Select callers (and just one of the duplicate-ID declarations), but
        # still derive their public summaries from every reachable/ambiguous
        # function, including ones whose own summaries will never be built.
        wanted = {'root', 'loop_a', 'clean_a', 'missing_caller', 'duplicate_caller', 'duplicate_a'}
        for order in (tuple(ir.functions), tuple(reversed(ir.functions))):
            ir.functions = {name: ir.functions[name] for name in order}
            expected = {name: summaries[name] for name in order if name in wanted}
            with patch.object(checked_dependencies, 'FunctionDependencySummary',
                              wraps=checked_dependencies.FunctionDependencySummary) as constructed:
                selected = checked_dependencies._checked_function_dependencies(
                    ir, select=lambda name, function: name in wanted)
            self.assertEqual(checked_function_dependencies(ir), summaries)
            self.assertEqual(selected, expected)
            self.assertEqual(tuple(selected), tuple(expected))
            self.assertEqual([call.args[0] for call in constructed.call_args_list], list(expected))

    def test_selection_does_not_skip_or_precede_global_malformed_metadata(self):
        from crank_lang.frontend.frontend import Ty
        ir, _ = self.summaries('fn selected()->i32 { return 1 } fn omitted()->i32 { return 2 }')
        # The type walk sees malformed metadata in the omitted function before
        # the materialization decision can inspect or omit any function.
        ir.functions['omitted'].attrs['metadata'] = Ty('i32', args=None)
        with self.assertRaises(TypeError) as expected:
            checked_function_dependencies(ir)
        with patch.object(checked_dependencies, 'FunctionDependencySummary') as constructed:
            selected = Mock(return_value=False)
            with self.assertRaises(TypeError) as actual:
                checked_dependencies._checked_function_dependencies(ir, select=selected)
            selected.assert_not_called()
            constructed.assert_not_called()
        self.assertEqual(actual.exception.args, expected.exception.args)


def _walk(root):
    pending = [root]
    seen = set()
    while pending:
        node = pending.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        yield node
        pending.extend(node.children)
        for value in node.attrs.values():
            if hasattr(value, 'kind') and hasattr(value, 'attrs'):
                pending.append(value)
            elif type(value) in (tuple, list):
                pending.extend(item for item in value
                               if hasattr(item, 'kind') and hasattr(item, 'attrs'))


if __name__ == '__main__':
    unittest.main()
