"""Destruction policy and cleanup scheduling independent of C emission."""
from dataclasses import FrozenInstanceError
from types import SimpleNamespace
import unittest

from crank_lang.frontend.frontend import Ty, VOID
from crank_lang.backends.shared.backend_cleanup import (CleanupScheduler, Scope, Owner, Deferred, DestructionPlans,
                             ReleaseArena, ReleaseNativeProvider, ReleaseBuffer, OnSuccess, ForEach,
                             ForEachBuffer, DestroyField, OnVariant, ClearTag, CallDrop)


BUFFER = Ty('buffer', Ty('u8'))


def record(kind, *fields, attrs=None):
    return SimpleNamespace(kind=kind, attrs=attrs or {}, children=[
        SimpleNamespace(value=name, attrs={'type': ty}) for name, ty in fields])


def execute(plan, value, events):
    """Tiny non-C consumer that makes ordering, guards and clearing observable."""
    for action in plan.actions:
        if isinstance(action, ReleaseBuffer):
            events.append(value['data'])
            value.update(data=None, len=0)
        elif isinstance(action, OnSuccess):
            if not value['failed']:
                execute(action.payload, value['value'], events)
        elif isinstance(action, ForEach):
            for i in range(action.count):
                execute(action.element, value[i], events)
        elif isinstance(action, DestroyField):
            execute(action.plan, value[action.name], events)
        elif isinstance(action, OnVariant):
            if value['tag'] == action.tag:
                execute(action.payload, value['payload'], events)
        elif isinstance(action, ClearTag):
            value['tag'] = 0
        else:
            raise AssertionError(action)


def buffer(name):
    return {'data': name, 'len': 1}


class DestructionTests(unittest.TestCase):
    def setUp(self):
        self.plans = DestructionPlans({
            'Pair': record('record', ('first', BUFFER), ('scalar', Ty('i32')), ('last', BUFFER)),
            'Choice': record('enum', ('none', VOID), ('pair', Ty('Pair')), ('plain', Ty('u8'))),
            'Units': record('enum', ('none', VOID)),
            'Empty': record('record'),
        })

    def test_scalars_empty_records_and_borrowed_storage(self):
        for ty in (VOID, Ty('u8'), Ty('i32'), Ty('usize'), Ty('str'), Ty('Empty'), Ty('slice', Ty('u8'))):
            plan = self.plans.plan(ty)
            self.assertFalse(plan.owns)
            self.assertEqual(plan.actions, ())
        borrowed = self.plans.plan(Ty('slice', BUFFER))
        self.assertFalse(borrowed.owns)  # Borrowed descriptors never own their pointees.
        self.assertEqual(borrowed.actions, ())

    def test_buffer_release_clears_descriptor(self):
        plan = self.plans.plan(BUFFER)
        self.assertTrue(plan.owns)
        value, events = buffer('allocation'), []
        execute(plan, value, events)
        self.assertEqual(events, ['allocation'])
        self.assertEqual(value, {'data': None, 'len': 0})

    def test_nested_error_enum_array_record_order_and_guards(self):
        ty = Ty('error', Ty('array', Ty('Choice'), 3))
        plan = self.plans.plan(ty)
        payload = [
            {'tag': 2, 'payload': {'first': buffer('a'), 'last': buffer('b')}},
            {'tag': 1},
            {'tag': 2, 'payload': {'first': buffer('c'), 'last': buffer('d')}},
        ]
        events = []
        execute(plan, {'failed': True}, events)  # Inactive storage need not exist.
        self.assertEqual(events, [])
        execute(plan, {'failed': False, 'value': payload}, events)
        self.assertEqual(events, ['b', 'a', 'd', 'c'])
        self.assertEqual([v['tag'] for v in payload], [0, 0, 0])
        execute(plan, {'failed': False, 'value': payload}, events)
        self.assertEqual(events, ['b', 'a', 'd', 'c'])

    def test_empty_array_and_nonowning_enum(self):
        empty = self.plans.plan(Ty('array', BUFFER, 0))
        self.assertTrue(empty.owns)
        self.assertEqual(empty.actions[0].count, 0)
        execute(empty, [], [])
        units = self.plans.plan(Ty('Units'))
        self.assertFalse(units.owns)
        self.assertEqual(units.actions, (ClearTag(),))
        value = {'tag': 1}
        execute(units, value, [])
        self.assertEqual(value['tag'], 0)
        self.assertEqual(self.plans.plan(Ty('error', Ty('Units'))).actions, ())
        self.assertEqual(self.plans.plan(Ty('error', VOID)).actions, ())

    def test_drop_call_runs_before_owning_fields(self):
        plans = DestructionPlans({
            'Handle': record('record', ('fd', Ty('i32')), attrs={'drop': 'Drop__Handle__drop'}),
            'Holder': record('record', ('data', BUFFER), attrs={'drop': 'Drop__Holder__drop'}),
            'Plain': record('record', ('fd', Ty('i32'))),
        })
        handle = plans.plan(Ty('Handle'))
        self.assertTrue(handle.owns)
        self.assertEqual(handle.actions, (CallDrop('Drop__Handle__drop'),))
        holder = plans.plan(Ty('Holder')).actions
        self.assertEqual(holder[0], CallDrop('Drop__Holder__drop'))
        self.assertIsInstance(holder[1], DestroyField)
        self.assertFalse(plans.plan(Ty('Plain')).owns)
        self.assertEqual(plans.plan(Ty('Plain')).actions, ())

    def test_cache_sharing_and_immutability(self):
        plan = self.plans.plan(Ty('Pair'))
        self.assertIs(plan, self.plans.plan(Ty('Pair')))
        self.assertEqual([a.name for a in plan.actions], ['last', 'first'])
        self.assertIs(plan.actions[0].plan, plan.actions[1].plan)
        with self.assertRaises(FrozenInstanceError):
            plan.owns = False
        with self.assertRaises(FrozenInstanceError):
            plan.actions[0].name = 'changed'
        records = {}
        for i in range(35):
            child = BUFFER if i == 0 else Ty(f'R{i-1}')
            records[f'R{i}'] = record('record', ('a', child), ('b', child))
        current = DestructionPlans(records).plan(Ty('R34'))
        for _ in range(35):
            self.assertIs(current.actions[0].plan, current.actions[1].plan)
            current = current.actions[0].plan

    def test_invalid_types_and_cycles_do_not_poison_cache(self):
        for ty in (Ty('unknown'), Ty('buffer'), Ty('array', BUFFER, -1), Ty('array', BUFFER, None)):
            with self.assertRaises(ValueError):
                self.plans.plan(ty)
        registry = DestructionPlans({'A': record('record', ('next', Ty('error', Ty('A'))))})
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, 'Recursive destruction'):
                registry.plan(Ty('A'))
        self.assertEqual(registry.plan(BUFFER).actions, (ReleaseBuffer(),))


class DestructionOrderTableTests(unittest.TestCase):
    """One assertion per row of the typed order table (SPEC.md, Destruction order)."""
    def setUp(self):
        self.plans = DestructionPlans({
            'Pair': record('record', ('first', BUFFER), ('scalar', Ty('i32')), ('last', Ty('ByteBuilder'))),
            'Choice': record('enum', ('none', VOID), ('pair', Ty('Pair')), ('plain', Ty('u8')), ('bytes', BUFFER)),
        })

    def actions(self, ty):
        plan = self.plans.plan(ty)
        self.assertTrue(plan.owns)
        return plan.actions

    def test_record_destroys_owning_fields_in_reverse_declaration_order(self):
        self.assertEqual([(type(a), a.name) for a in self.actions(Ty('Pair'))],
                         [(DestroyField, 'last'), (DestroyField, 'first')])

    def test_enum_destroys_the_active_payload_then_clears_the_tag(self):
        actions = self.actions(Ty('Choice'))
        self.assertEqual([(type(a), getattr(a, 'tag', None)) for a in actions],
                         [(OnVariant, 2), (OnVariant, 4), (ClearTag, None)])

    def test_fixed_array_destroys_elements_ascending(self):
        (action,) = self.actions(Ty('array', BUFFER, 3))
        self.assertEqual((type(action), action.count), (ForEach, 3))
        events, value = [], [buffer('a'), buffer('b'), buffer('c')]
        execute(self.plans.plan(Ty('array', BUFFER, 3)), value, events)
        self.assertEqual(events, ['a', 'b', 'c'])

    def test_buffer_destroys_committed_elements_then_its_backing(self):
        self.assertEqual([type(a) for a in self.actions(Ty('buffer', BUFFER))], [ForEachBuffer, ReleaseBuffer])
        self.assertEqual(self.actions(BUFFER), (ReleaseBuffer(),))

    def test_error_union_destroys_the_payload_only_on_success(self):
        (action,) = self.actions(Ty('error', BUFFER))
        self.assertIsInstance(action, OnSuccess)
        events = []
        execute(self.plans.plan(Ty('error', BUFFER)), {'failed': True, 'value': buffer('lost')}, events)
        self.assertEqual(events, [])

    def test_arena_byte_builder_and_native_allocator_are_one_release_action(self):
        self.assertEqual(self.actions(Ty('Arena')), (ReleaseArena(),))
        self.assertEqual(self.actions(Ty('ByteBuilder')), (ReleaseBuffer(),))
        self.assertEqual(self.actions(Ty('NativeAllocator')), (ReleaseNativeProvider(),))

    def test_types_that_own_nothing_have_no_action(self):
        for ty in (Ty('ref', BUFFER), Ty('slice', Ty('u8')), Ty('str'), Ty('Allocator'), Ty('SystemAllocator'),
                   VOID, Ty('bool'), Ty('i32'), Ty('u32'), Ty('i64'), Ty('u64'), Ty('usize'), Ty('u8'),
                   Ty('f32'), Ty('f64'), Ty('array', Ty('i32'), 4), Ty('error', Ty('i32'))):
            with self.subTest(ty=ty):
                plan = self.plans.plan(ty)
                self.assertFalse(plan.owns)
                self.assertEqual(plan.actions, ())


class ExitKindOrderTests(unittest.TestCase):
    """Every exit kind runs defers last in, first out, per scope from inner to outer."""
    def test_scheduler_yields_each_scope_inner_to_outer_defers_before_owners(self):
        scheduler = CleanupScheduler()
        for depth in range(3):
            scope = scheduler.push()
            scope.add_owner(f'owner{depth}a', BUFFER)
            scope.defer(f'defer{depth}a', {}, [])
            scope.add_owner(f'owner{depth}b', BUFFER)
            scope.defer(f'defer{depth}b', {}, [])
        def order(depth):
            return [item.expression if isinstance(item, Deferred) else item.value for item in scheduler.unwind(depth)]
        per_scope = lambda d: [f'defer{d}b', f'defer{d}a', f'owner{d}b', f'owner{d}a']
        self.assertEqual(order(2), per_scope(2))                                # fall-through of the inner block
        self.assertEqual(order(1), per_scope(2) + per_scope(1))                 # break and continue leave the loop body
        self.assertEqual(order(0), per_scope(2) + per_scope(1) + per_scope(0))  # return and try leave the function

    def test_exit_kinds_agree_on_four_backends(self):
        import shutil
        import tempfile
        from pathlib import Path
        if not (shutil.which('node') and shutil.which('clang')):
            self.skipTest('Node and Clang are required')
        from tools.checks import fuzz_differential as fuzz
        source = (Path(__file__).resolve().parent / 'pass' / 'cleanup-exit-order.crk').read_text()
        with tempfile.TemporaryDirectory() as folder:
            results = fuzz.execute(source, folder)
        self.assertEqual(set(results), {'interpreter', 'native', 'clang-wasm', 'direct-wasm'})
        self.assertFalse(fuzz.divergence(results), results)
        # fall-through, return, continue, break, try propagation, then return after a later defer.
        self.assertEqual(results['interpreter']['output'].decode().split(),
                         ['2', '1', '4', '3', '10', '21', '22', '5', '-1', '6', '5', '0'])

    def four_backends(self, name):
        """The output lines of a tests/pass program, which the four backends must agree on."""
        import shutil
        import tempfile
        from pathlib import Path
        if not (shutil.which('node') and shutil.which('clang')):
            self.skipTest('Node and Clang are required')
        from tools.checks import fuzz_differential as fuzz
        source = (Path(__file__).resolve().parent / 'pass' / name).read_text()
        with tempfile.TemporaryDirectory() as folder:
            results = fuzz.execute(source, folder)
        self.assertEqual(set(results), {'interpreter', 'native', 'clang-wasm', 'direct-wasm'})
        self.assertFalse(fuzz.divergence(results), results)
        return results['interpreter']['output'].decode().splitlines()

    def test_temporaries_of_a_left_statement_end_after_its_defers_on_four_backends(self):
        self.assertEqual(self.four_backends('temporary-exit-order.crk'), [
            'inner defer 2', 'drop 4', 'drop 3', 'drop 2', 'outer defer 1', 'drop 1', '7',           # return value
            'in the branch', 'inner defer 7', 'drop 7', 'drop 6', 'after the if', 'outer defer 5', 'drop 5', '0',
            'inner defer 7', 'drop 7', 'outer defer 5', 'drop 6', 'drop 5', '60',                    # return in the branch
            'inner defer', 'loop defer 0', 'drop 8', 'inner defer', 'loop defer 1', 'drop 8'])       # continue, break

    def test_an_owner_moved_in_an_inner_block_ends_there_on_four_backends(self):
        self.assertEqual(self.four_backends('moved-in-branch.crk'), [
            'bare inner 0', 'bare outer 0', 'bare after 0', 'loop inside 0', 'loop after 0',
            'record inside 0', 'record after 0', 'enum inside 0', 'enum after 0',
            'renamed inside 1', 'sees 2', 'renamed after 0', 'replaced inside 2', 'sees 2', 'replaced after 0',
            'pushed inside 2', 'sees 2', 'pushed after 0', 'end 0'])

    def test_a_cleanup_body_sees_the_same_live_allocations_on_four_backends(self):
        lines = self.four_backends('cleanup-live-order.crk')
        # The buffer declared after the Cleanup value is gone when its body runs, the one before it is not.
        for how, result in enumerate((5, -1, -1, 8, 6)):
            at = lines.index(f'exits {how} {result} 0')
            self.assertEqual(lines[at - 2:at], ['defer 116 2', 'drop 1 1'])
        at = lines.index('tasks 1 -1 0')
        self.assertEqual(lines[at - 2:at], ['drop 101 3', 'drop 100 1'])


class CleanupSchedulerTests(unittest.TestCase):
    def test_nested_unwind_order_and_repeatability(self):
        scheduler = CleanupScheduler()
        outer = scheduler.push()
        a = outer.add_owner('a', BUFFER)
        b = outer.add_owner('b', BUFFER)
        d1 = outer.defer('first', {}, [])
        d2 = outer.defer('second', {}, [])
        inner = scheduler.push()
        c = inner.add_owner('c', BUFFER)
        d3 = inner.defer('inner', {}, [])
        expected = [d3, c, d2, d1, b, a]
        self.assertEqual(list(scheduler.unwind(0)), expected)
        self.assertEqual(list(scheduler.unwind(0)), expected)
        self.assertEqual(list(scheduler.unwind(1)), [d3, c])
        self.assertEqual(list(scheduler.unwind(2)), [])
        self.assertEqual(len(scheduler), 2)
        self.assertIs(scheduler.pop(), inner)
        self.assertIs(scheduler.current, outer)

    def test_temporary_partition_retains_order_and_pre_mark_owners(self):
        scope = Scope()
        old = scope.add_owner('old', BUFFER, temporary=True)
        start = scope.mark()
        t1 = scope.add_owner('t1', Ty('error', BUFFER), temporary=True)
        local1 = scope.add_owner('local1', BUFFER)
        t2 = scope.add_owner('t2', BUFFER, temporary=True)
        local2 = scope.add_owner('local2', BUFFER)
        self.assertEqual(scope.release_temporaries(start), (t2, t1))
        self.assertEqual(scope.owners, [old, local1, local2])
        self.assertEqual(scope.release_temporaries(start), ())

    def test_deferred_snapshots_are_shallow_and_opaque(self):
        scope = Scope()
        token, expr = object(), object()
        env, caps = {'x': token}, [('IO', token)]
        deferred = scope.defer(expr, env, caps)
        env['x'] = object()
        caps.append(('Other', object()))
        self.assertIs(deferred.expression, expr)
        self.assertIs(deferred.environment['x'], token)
        self.assertEqual(deferred.capabilities, [('IO', token)])

    def test_deferred_temporaries_are_released_before_next_cleanup(self):
        scheduler = CleanupScheduler()
        outer = scheduler.push()
        outer.add_owner('outer-owner', BUFFER)
        outer.defer('outer-defer', {}, [])
        inner = scheduler.push()
        inner.add_owner('inner-owner', BUFFER)
        inner.defer('inner-defer', {}, [])
        events = []
        for entry in scheduler.unwind(0):
            if isinstance(entry, Deferred):
                events.append(entry.expression)
                current = scheduler.current  # Outer defer still uses current inner scope.
                start = current.mark()
                current.add_owner(entry.expression + '-temp', BUFFER, temporary=True)
                events.extend(o.value for o in current.release_temporaries(start))
            elif isinstance(entry, Owner):
                events.append(entry.value)
        self.assertEqual(events, ['inner-defer', 'inner-defer-temp', 'inner-owner',
                                  'outer-defer', 'outer-defer-temp', 'outer-owner'])
        self.assertEqual([o.value for o in inner.owners], ['inner-owner'])

    def test_pending_argument_owners_remain_available_for_early_unwind(self):
        scheduler = CleanupScheduler()
        scope = scheduler.push()
        local = scope.add_owner('local', BUFFER)
        start = scope.mark()
        first = scope.add_owner('arg1', BUFFER, temporary=True)
        second = scope.add_owner('arg2', Ty('error', BUFFER), temporary=True)
        self.assertEqual(list(scheduler.unwind(0)), [second, first, local])
        self.assertEqual(scope.owners, [local, first, second])
        self.assertEqual(scope.release_temporaries(start), (second, first))
        self.assertEqual(list(scheduler.unwind(0)), [local])

    def test_a_propagating_try_ends_pending_arguments_before_defers(self):
        scheduler = CleanupScheduler()
        outer = scheduler.push()
        outer_local = outer.add_owner('outer-local', BUFFER)
        outer_defer = outer.defer('outer-defer', {}, [])
        outer_pending = outer.add_owner('outer-arg', BUFFER, temporary=True)
        inner = scheduler.push()
        local = inner.add_owner('local', BUFFER)
        deferred = inner.defer('defer', {}, [])
        first = inner.add_owner('arg1', BUFFER, temporary=True)
        second = inner.add_owner('arg2', BUFFER, temporary=True)
        # Rule 7, then rule 3, per scope from inner to outer.
        self.assertEqual(list(scheduler.unwind(0, pending_first=True)), [second, first, deferred, local, outer_pending, outer_defer, outer_local])
        # Other exits keep rule 3 alone.
        self.assertEqual(list(scheduler.unwind(0)), [deferred, second, first, local, outer_defer, outer_pending, outer_local])
        scheduler.forget(second.value)
        self.assertEqual(list(scheduler.unwind(1, pending_first=True)), [first, deferred, local])

    def test_pending_arguments_end_before_defers_on_four_backends(self):
        import shutil
        import tempfile
        from pathlib import Path
        if not (shutil.which('node') and shutil.which('clang')):
            self.skipTest('Node and Clang are required')
        from tools.checks import fuzz_differential as fuzz
        source = (Path(__file__).resolve().parent / 'pass' / 'try-pending-before-defer.crk').read_text()
        with tempfile.TemporaryDirectory() as folder:
            results = fuzz.execute(source, folder)
        self.assertEqual(set(results), {'interpreter', 'native', 'clang-wasm', 'direct-wasm'})
        self.assertFalse(fuzz.divergence(results), results)
        self.assertEqual(results['interpreter']['output'].decode().splitlines(), [
            'drop 2', 'defer sees outer 1', 'drop 1', '-1',           # the pending argument 2, then the defer, then the local
            'drop 3', 'drop 2', 'defer sees outer 1', 'drop 1', '5',  # no failure: the callee ends its arguments
            'drop 32', 'drop 31', 'defer nested', 'drop 30', '-1'])   # a literal under construction is pending too

    def test_a_pending_buffer_is_released_before_defers_on_four_backends(self):
        import shutil
        import tempfile
        from pathlib import Path
        if not (shutil.which('node') and shutil.which('clang')):
            self.skipTest('Node and Clang are required')
        from tools.checks import fuzz_differential as fuzz
        source = (Path(__file__).resolve().parent / 'pass' / 'try-pending-buffer.crk').read_text()
        with tempfile.TemporaryDirectory() as folder:
            results = fuzz.execute(source, folder)
        self.assertEqual(set(results), {'interpreter', 'native', 'clang-wasm', 'direct-wasm'})
        self.assertFalse(fuzz.divergence(results), results)
        self.assertEqual(results['interpreter']['output'].decode().splitlines(), ['defer live 0', 'caught', '0'])

    def test_each_try_lowering_ends_pending_arguments_first_on_four_backends(self):
        import shutil
        import tempfile
        from pathlib import Path
        if not (shutil.which('node') and shutil.which('clang')):
            self.skipTest('Node and Clang are required')
        from tools.checks import fuzz_differential as fuzz
        source = (Path(__file__).resolve().parent / 'pass' / 'try-pending-paths.crk').read_text()
        with tempfile.TemporaryDirectory() as folder:
            results = fuzz.execute(source, folder)
        self.assertEqual(set(results), {'interpreter', 'native', 'clang-wasm', 'direct-wasm'})
        self.assertFalse(fuzz.divergence(results), results)
        self.assertEqual(results['interpreter']['output'].decode().splitlines(), [
            'drop 1', 'defer scalar', '-1',                                   # a scalar result
            'drop 2', 'defer checked', '-1',                                  # a checked sum that overflows
            'drop 3', 'defer slab', '3', 'drop 3', 'defer slab', '-1',        # a push that fits, then a full slab
            'drop 4', 'defer catch', '-1',                                    # the right side of catch
            'drop 6', 'defer inner 5', 'drop 5', 'defer outer', '-1'])

    def test_mixed_pending_arguments_end_in_one_reverse_order_on_four_backends(self):
        import shutil
        import tempfile
        from pathlib import Path
        if not (shutil.which('node') and shutil.which('clang')):
            self.skipTest('Node and Clang are required')
        from tools.checks import fuzz_differential as fuzz
        source = (Path(__file__).resolve().parent / 'pass' / 'try-pending-mixed.crk').read_text()
        with tempfile.TemporaryDirectory() as folder:
            results = fuzz.execute(source, folder)
        self.assertEqual(set(results), {'interpreter', 'native', 'clang-wasm', 'direct-wasm'})
        self.assertFalse(fuzz.divergence(results), results)
        # The buffer between the two Cleanup arguments is released between their drops.
        self.assertEqual(results['interpreter']['output'].decode().splitlines(),
                         ['drop 2 live 1', 'drop 1 live 0', 'defer live 0', 'caught', '0'])

    def test_invalid_depths_and_marks(self):
        scheduler = CleanupScheduler()
        scope = scheduler.push()
        for invalid in (-1, 2, None, True):
            with self.assertRaises(ValueError):
                list(scheduler.unwind(invalid))
        for invalid in (-1, 1, None, True):
            with self.assertRaises(ValueError):
                scope.release_temporaries(invalid)


if __name__ == '__main__':
    unittest.main()
