"""Cleanup scheduling scans: same order and emitted code as the plain scans, with less repeated work."""
import unittest
from pathlib import Path
from unittest import mock

from crank_lang.backends.c import backend as c_backend
from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.direct_wasm import direct_wasm
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.shared.backend_cleanup import (CleanupScheduler, DestructionPlan, DestructionPlans, Owner, Scope,
                                                        join_owners)
from crank_lang.frontend.frontend import Ty
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.ir.ir import lower

ROOT = Path(__file__).resolve().parents[1]
BUFFER = Ty('buffer', Ty('u8'))
# Conditional ownership, nested scopes and exits, pending arguments before defers, values that must be consumed.
PROGRAMS = ('condition-cleanup', 'drop-exactly-once', 'cleanup-exit-order', 'try-pending-before-defer', 'must-consume')


def plain_unwind(self, depth, pending_first=False):
    """The scan this module had before: every scope, every owner against every pending owner."""
    if type(depth) is not int or not 0 <= depth <= len(self.scopes):
        raise ValueError(f'Invalid cleanup depth: {depth}')
    for scope in reversed(self.scopes[depth:]):
        pending = [owner for owner in reversed(scope.owners) if owner.temporary and not owner.forgotten] if pending_first else []
        yield from pending
        yield from reversed(scope.defers)
        yield from (owner for owner in reversed(scope.owners) if not owner.forgotten and not any(owner is ended for ended in pending))


def plain_release(self, start):
    if type(start) is not int or not 0 <= start <= len(self.owners):
        raise ValueError(f'Invalid owner mark: {start}')
    suffix = self.owners[start:]
    self.owners[start:] = [owner for owner in suffix if not owner.temporary]
    return tuple(owner for owner in reversed(suffix) if owner.temporary and not owner.forgotten)


def plain_join(first, second):
    return [[x if x.forgotten else y for x, y in zip(a, b)] + b[len(a):] for a, b in zip(first, second)]


def nested():
    """Three scopes: owners and defers outside, an empty scope, then temporaries around a defer."""
    scheduler = CleanupScheduler()
    outer = scheduler.push()
    outer.add_owner('a', BUFFER)
    outer.add_owner('gone', BUFFER)
    outer.defer('outer defer', {}, [])
    outer.add_owner('held', BUFFER, temporary=True)
    scheduler.push()
    inner = scheduler.push()
    inner.add_owner('t1', BUFFER, temporary=True)
    inner.add_owner('b', BUFFER)
    inner.defer('first', {}, [])
    inner.defer('second', {}, [])
    inner.add_owner('t2', BUFFER, temporary=True)
    inner.add_owner('moved', BUFFER, temporary=True)
    scheduler.forget('gone')
    scheduler.forget('moved')
    return scheduler


def names(actions):
    return [getattr(action, 'value', None) or action.expression for action in actions]


class CountedType:
    """A type that owns nothing and counts how often it is hashed."""
    name, elem, size = 'ref', None, None

    def __init__(self):
        self.hashes = 0

    def __hash__(self):
        self.hashes += 1
        return 7

    def __eq__(self, other):
        return self is other


class UnwindScans(unittest.TestCase):
    def test_nested_scopes_keep_the_order_for_every_depth_and_exit_kind(self):
        scheduler = nested()
        self.assertEqual(names(scheduler.unwind(0)),
                         ['second', 'first', 't2', 'b', 't1', 'outer defer', 'held', 'a'])
        self.assertEqual(names(scheduler.unwind(0, True)),
                         ['t2', 't1', 'second', 'first', 'b', 'held', 'outer defer', 'a'])
        for depth in range(4):
            for pending_first in (False, True):
                found = list(scheduler.unwind(depth, pending_first))
                expected = list(plain_unwind(scheduler, depth, pending_first))
                self.assertEqual(len(found), len(expected))
                self.assertTrue(all(x is y for x, y in zip(found, expected)), (depth, pending_first))
        self.assertEqual(list(scheduler.unwind(3)), [])
        for depth in (-1, 4, True, 1.0):
            with self.assertRaises(ValueError):
                list(scheduler.unwind(depth))

    def test_equal_owners_are_told_apart_by_identity(self):
        scheduler = CleanupScheduler()
        scope = scheduler.push()
        scope.owners += [Owner('same', BUFFER, True), Owner('same', BUFFER), Owner('same', BUFFER, True)]
        found = list(scheduler.unwind(0, True))
        self.assertEqual([[x is owner for x in found].index(True) for owner in scope.owners], [1, 2, 0])
        self.assertEqual(len(found), 3)

    def test_owners_are_read_after_the_defers_of_their_scope(self):
        for pending_first in (False, True):
            scheduler = nested()
            inner, seen = scheduler.current, []
            for action in scheduler.unwind(0, pending_first):
                seen.append(getattr(action, 'value', None) or action.expression)
                if seen[-1] == 'second':
                    mark = inner.mark()
                    inner.add_owner('late', BUFFER)
                    inner.add_owner('scratch', BUFFER, temporary=True)
                    self.assertEqual(names(inner.release_temporaries(mark)), ['scratch'])
                if seen[-1] == 'first':
                    scheduler.forget('b')
            replay = nested()
            expected = []
            for action in plain_unwind(replay, 0, pending_first):
                expected.append(getattr(action, 'value', None) or action.expression)
                if expected[-1] == 'second':
                    replay.current.add_owner('late', BUFFER)
                if expected[-1] == 'first':
                    replay.forget('b')
            self.assertEqual(seen, expected)
            self.assertIn('late', seen)
            self.assertNotIn('b', seen)

    def test_a_scope_that_gains_an_owner_during_an_inner_defer_is_not_skipped(self):
        scheduler = CleanupScheduler()
        outer = scheduler.push()
        scheduler.push().defer('fill outer', {}, [])
        seen = []
        for action in scheduler.unwind(0):
            seen.append(getattr(action, 'value', None) or action.expression)
            if seen[-1] == 'fill outer':
                outer.add_owner('late', BUFFER)
        self.assertEqual(seen, ['fill outer', 'late'])

    def test_many_pending_owners_match_the_plain_scan(self):
        scheduler = CleanupScheduler()
        scope = scheduler.push()
        for index in range(300):
            scope.add_owner(f'v{index}', BUFFER, temporary=index % 3 != 0)
        scheduler.forget('v7')
        scheduler.forget('v9')
        found, expected = list(scheduler.unwind(0, True)), list(plain_unwind(scheduler, 0, True))
        self.assertEqual(len(found), 298)
        self.assertTrue(all(x is y for x, y in zip(found, expected)) and len(found) == len(expected))


class ScopeScans(unittest.TestCase):
    def test_release_at_the_mark_changes_nothing(self):
        scope = Scope()
        scope.add_owner('kept', BUFFER)
        owners, before = scope.owners, list(scope.owners)
        self.assertEqual(scope.release_temporaries(scope.mark()), ())
        self.assertIs(scope.owners, owners)
        self.assertEqual(scope.owners, before)
        for mark in (-1, 2, True, None):
            with self.assertRaises(ValueError):
                scope.release_temporaries(mark)

    def test_release_matches_the_plain_scan(self):
        for start in range(6):
            scopes = []
            for release in (Scope.release_temporaries, plain_release):
                scope = Scope()
                for index, temporary in enumerate((False, True, True, False, True)):
                    scope.add_owner(index, BUFFER, temporary=temporary)
                scope.owners[2] = Owner(2, BUFFER, True, forgotten=True)
                owners = scope.owners
                scopes.append((release(scope, start), list(scope.owners), scope.owners is owners))
            self.assertEqual(scopes[0], scopes[1], start)
            self.assertIsInstance(scopes[0][0], tuple)

    def test_conditional_ownership_joins_like_the_plain_scan(self):
        scheduler = CleanupScheduler()
        scheduler.push().add_owner('outer', BUFFER)
        scheduler.push()
        scheduler.push().add_owner('inner', BUFFER)
        scheduler.current.add_owner('other', BUFFER)
        before = scheduler.snapshot()
        scheduler.forget('inner')                    # the body moves one owner
        scheduler.scopes[1].add_owner('body', BUFFER)
        after_body = scheduler.snapshot()
        scheduler.restore(before)
        scheduler.forget('outer')                    # the else branch moves another
        scheduler.current.add_owner('else', BUFFER)
        after_else = scheduler.snapshot()
        joined = join_owners(after_body, after_else)
        expected = plain_join(after_body, after_else)
        self.assertEqual(joined, expected)
        for found, wanted, second in zip(joined, expected, after_else):
            self.assertTrue(all(x is y for x, y in zip(found, wanted)))
            self.assertIsNot(found, second)          # a join never aliases a snapshot
        scheduler.restore(joined)
        self.assertEqual([[(o.value, o.forgotten) for o in scope.owners] for scope in scheduler.scopes],
                         [[('outer', True)], [], [('inner', True), ('other', False), ('else', False)]])
        self.assertEqual(names(scheduler.unwind(0)), ['else', 'other'])
        self.assertEqual(join_owners([[], [Owner(1, BUFFER)]], [[Owner(2, BUFFER)]]), [[Owner(2, BUFFER)]])


class PlanLookups(unittest.TestCase):
    def test_a_known_plan_hashes_its_type_once(self):
        plans, ty = DestructionPlans(), CountedType()
        first = plans.plan(ty)
        self.assertEqual(first, DestructionPlan(ty, False))
        ty.hashes = 0
        self.assertIs(plans.plan(ty), first)
        self.assertEqual(ty.hashes, 1)
        self.assertEqual(plans.drop_functions(ty), ())
        ty.hashes = 0
        self.assertEqual(plans.drop_functions(ty), ())
        self.assertFalse(plans.calls_drop(ty))
        self.assertEqual(ty.hashes, 2)

    def test_recursive_and_unknown_types_are_still_rejected(self):
        plans = DestructionPlans()
        for _ in range(2):
            with self.assertRaisesRegex(ValueError, 'Unknown destruction type'):
                plans.plan(Ty('Missing'))
        self.assertEqual(plans._active, set())


class EmittedCode(unittest.TestCase):
    def emit(self, name):
        _, checker, diagnostics, _ = ModuleLoader().load(ROOT / 'tests' / 'pass' / f'{name}.crk')
        self.assertEqual(diagnostics, [])
        return CBackend(lower(checker), profile='hosted').generate(), DirectWasmBackend(lower(checker)).generate()

    def test_c_and_direct_wasm_match_the_plain_scans(self):
        for name in PROGRAMS:
            with self.subTest(name):
                found = self.emit(name)
                with mock.patch.object(CleanupScheduler, 'unwind', plain_unwind), \
                        mock.patch.object(Scope, 'release_temporaries', plain_release), \
                        mock.patch.object(c_backend, 'join_owners', plain_join), \
                        mock.patch.object(direct_wasm, 'join_owners', plain_join):
                    expected = self.emit(name)
                self.assertEqual(found[0], expected[0])
                self.assertEqual(found[1], expected[1])
                self.assertIn('uni_', found[0][0])


if __name__ == '__main__':
    unittest.main()
