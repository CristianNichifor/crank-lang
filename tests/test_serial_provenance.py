"""Reusing a projection's base value in arena provenance changes no fact and no diagnostic.

address() derives the storage of an unplaced projection from its base again.
ArenaProvenance.operand keeps the value expr() already computed for that base
until binding state, the pass or the defer mode can differ. The reference
below evaluates every base again, as before.
"""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Fault
from crank_lang.semantics import arena_provenance
from crank_lang.semantics.arena_provenance import ArenaProvenance, Value, needs_arena_provenance
from tools.checks.conformance import checked

ROOT = Path(__file__).resolve().parent.parent

# A ref argument is lowered to a deref of the borrow, which has no place: its
# address comes from the borrow's operand. Each level holds a call with such
# an argument, so evaluating the operand twice doubles the work per level.
NESTED = '''import "base:mem"

error Error { include mem.ArenaError }

type Cell { n: usize }

fn pick(c: ref Cell) -> usize { return c.n }

fn main() -> Error!void {
    mut heap = system_allocator()
    mut a = try arena(mut heap, 256)
    mut items = try buffer.reserve(u8, mut a, 4)
    try buffer.push(mut items, 7)
    let cells = [2]Cell { Cell { n: 1 }, Cell { n: 0 } }
    print(pick(%s), items.len)
    return
}
'''
# The loop reads the list before the push that grows its provenance.
CARRIED = '''import "core:owned_list"
import "base:mem"

error Error { include mem.ArenaError }

fn same(n: ref usize) -> usize { return n }

fn main() -> Error!void {
    mut heap = system_allocator()
    mut slabs = try arena(mut heap, 1024)
    mut children = try arena(mut heap, 512)
    mut list = try owned_list.with_capacity(Buffer(u8), mut slabs, 0)
    mut n = 0
    while n < 2 {
        let at = n as usize
        assert_equal(list.storage.len, same(ref at))
        mut child = try buffer.reserve(u8, mut children, 1)
        try owned_list.push(Buffer(u8), mut list, move child)
        n += 1
    }
    return
}'''
LEAK = '''import "base:mem"

error Error { include mem.ArenaError }

type Box { items: Buffer(u8) }

fn size(box: ref Box) -> usize { return box.items.len }
fn make(a: mut Arena) -> Error!Buffer(u8) { return try buffer.reserve(u8, mut a, 1) }
fn leak() -> Error!Box {
    mut heap = system_allocator()
    mut a = try arena(mut heap, 64)
    let box = Box { items: try make(mut a) }
    assert_equal(size(ref box), 0)
    return move box
}
fn main() { let unused = leak() }'''
CORPUS = ('tests/pass/closure-in-places.crk', 'tests/pass/closure-arena-lifetimes.crk',
          'tests/pass/config-arena-copies.crk', 'tests/pass/dyn-view.crk',
          'tests/pass/closure-generic-captures.crk')


def nested(depth):
    text = 'ref cells[0]'
    for _ in range(depth): text = f'ref cells[pick({text})]'
    return NESTED % text


class Counted(ArenaProvenance):
    evaluations = 0

    def _expr(self, node, arena_operand=False, constructor=False):
        self.evaluations += 1
        return super()._expr(node, arena_operand, constructor)


class Reevaluating(Counted):
    """The reference: every projection base is evaluated again for its address."""
    reuse_operands = False


class Differential:
    """Runs the reference on a copy of each analyzed program and compares."""

    def __init__(self):
        self.runs = self.faults = self.evaluations = self.reference_evaluations = 0
        self.passes = self.reference_passes = self.replays = self.reference_replays = 0
        self.mismatches, self.outcomes = [], []

    @staticmethod
    def outcome(analysis, ir):
        try:
            analysis.run()
        except Fault as fault:
            diagnostic = fault.diagnostic
            return fault, ('fault', diagnostic.code, diagnostic.message, diagnostic.token, diagnostic.hint)
        # A copied set may list equal members in another order.
        info = sorted((identity, sorted(((key, sorted(value) if isinstance(value, set) else value)
                                         for key, value in entry.items()), key=lambda item: item[0]))
                      for identity, entry in ir.binding_info.items())
        return None, ('ok', json.dumps(ir.dump(), sort_keys=True, default=str), repr(info))

    def analyze(self, ir):
        if not needs_arena_provenance(ir):
            return
        twin = copy.deepcopy(ir)
        reference = Reevaluating(twin)
        _, expected = self.outcome(reference, twin)
        analysis = Counted(ir)
        fault, found = self.outcome(analysis, ir)
        self.runs += 1
        self.evaluations += analysis.evaluations
        self.reference_evaluations += reference.evaluations
        self.passes += analysis.passes; self.reference_passes += reference.passes
        self.replays += analysis.replays; self.reference_replays += reference.replays
        self.faults += fault is not None
        self.outcomes.append(found)
        if found != expected:
            self.mismatches.append((expected[:4], found[:4]))
        if fault is not None:
            raise fault

    def __enter__(self):
        self.patch = patch.object(arena_provenance, 'analyze_arena_provenance', self.analyze)
        self.patch.start()
        return self

    def __exit__(self, *exc):
        self.patch.stop()


def compile_source(source):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / 'probe.crk'
        path.write_text(source)
        return checked(path)


def measured(source):
    with Differential() as differential:
        compile_source(source)
    return differential


class OperandReuseTests(unittest.TestCase):
    def test_nested_ref_arguments_are_evaluated_once_with_the_same_facts(self):
        shallow, middle, deep = (measured(nested(depth)) for depth in (4, 7, 10))
        for run in (shallow, middle, deep):
            self.assertEqual(run.mismatches, [])
            self.assertEqual(run.runs, 1)
            self.assertEqual((run.passes, run.replays), (run.reference_passes, run.reference_replays))
        # One evaluation per expression: each level adds the same count.
        self.assertEqual(deep.evaluations - middle.evaluations, middle.evaluations - shallow.evaluations)
        # The reference doubles per level.
        self.assertGreater(deep.reference_evaluations, 2 ** 10)
        self.assertEqual(deep.reference_evaluations - middle.reference_evaluations,
                         8 * (middle.reference_evaluations - shallow.reference_evaluations))
        self.assertLess(deep.evaluations * 100, deep.reference_evaluations)

    def test_nested_ref_arguments_keep_their_arena_roots(self):
        ir = compile_source(nested(6))
        roots = {info['name']: [ir.binding_info[root]['name'] for root in info.get('arena_roots', ())]
                 for info in ir.binding_info.values()}
        self.assertEqual(roots['items'], ['a'])
        self.assertEqual(roots['a'], ['a'])
        self.assertEqual(roots['cells'], [])

    def test_loop_carried_store_is_replayed_and_matches(self):
        run = measured(CARRIED)
        self.assertEqual(run.mismatches, [])
        self.assertGreater(run.replays, 0)
        self.assertEqual((run.passes, run.replays), (run.reference_passes, run.reference_replays))
        self.assertLessEqual(run.evaluations, run.reference_evaluations)

    def test_escaping_local_arena_is_refused_at_the_same_place(self):
        with Differential() as differential:
            with self.assertRaises(Fault) as raised:
                compile_source(LEAK)
        self.assertEqual(differential.mismatches, [])
        self.assertEqual(differential.faults, 1)
        diagnostic = raised.exception.diagnostic
        self.assertEqual((diagnostic.code, diagnostic.token.line), ('E172', 14))
        self.assertIn('Returned storage cannot outlive its local Arena', diagnostic.message)

    def test_corpus_fixtures_with_unplaced_projections_match(self):
        rejects = sorted(path for path in ROOT.glob('tests/reject/*.crk') if 'arena' in path.name.lower())[:12]
        with Differential() as differential:
            for path in [*(ROOT / name for name in CORPUS), *rejects]:
                try:
                    checked(path)
                except Fault:
                    pass
        self.assertEqual(differential.mismatches, [])
        self.assertGreaterEqual(differential.runs, len(CORPUS))
        self.assertLess(differential.evaluations, differential.reference_evaluations)
        self.assertEqual((differential.passes, differential.replays),
                         (differential.reference_passes, differential.reference_replays))


class Probe(ArenaProvenance):
    """operand() alone: expr is counted and may change state as a store does."""

    def __init__(self, changes=False):
        self.operands, self.epoch, self.calls, self.changes = {}, 0, 0, changes

    def expr(self, node, arena_operand=False, constructor=False):
        self.calls += 1
        if self.changes: self.invalidate()
        return Value({('slab',): frozenset({self.calls})})


class InvalidationTests(unittest.TestCase):
    def test_a_value_is_reused_until_state_can_change(self):
        probe, node = Probe(), object()
        first = probe.operand(node)
        self.assertIs(probe.operand(node), first)
        self.assertEqual(probe.calls, 1)
        probe.invalidate()
        self.assertIsNot(probe.operand(node), first)
        self.assertEqual(probe.calls, 2)

    def test_an_evaluation_that_changes_state_is_not_kept(self):
        probe, node = Probe(changes=True), object()
        probe.operand(node); probe.operand(node)
        self.assertEqual(probe.calls, 2)
        self.assertEqual(probe.operands, {})

    def test_the_reference_always_evaluates(self):
        probe, node = Probe(), object()
        probe.reuse_operands = False
        probe.operand(node); probe.operand(node)
        self.assertEqual(probe.calls, 2)

    def test_every_state_change_invalidates(self):
        """bind, store, alias, each statement, each pass and the end of a defer forget operand values."""
        import inspect
        for name in ('bind', 'store', 'alias', 'block', 'function'):
            self.assertIn('self.invalidate()', inspect.getsource(getattr(ArenaProvenance, name)), name)
        # A statement, a loop pass and a defer each invalidate in block().
        self.assertEqual(inspect.getsource(ArenaProvenance.block).count('self.invalidate()'), 3)

    def test_binding_changes_bump_the_epoch(self):
        ir = compile_source(nested(1))
        analysis = ArenaProvenance.__new__(ArenaProvenance)
        analysis.operands, analysis.epoch, analysis.enforce = {1: Value()}, 0, False
        analysis.values, analysis.aliases, analysis.read, analysis.stale = {}, {}, {}, 0
        analysis.parameter_index, analysis.info, analysis.ir = {}, ir.binding_info, ir
        analysis.bind(7, Value(), None)
        self.assertEqual((analysis.operands, analysis.epoch), ({}, 1))
        analysis.operands = {1: Value()}
        analysis.alias(8, arena_provenance.Place(7))
        self.assertEqual((analysis.operands, analysis.epoch), ({}, 2))
        analysis.operands = {1: Value()}
        analysis.nodes = {7: None}
        analysis.store(arena_provenance.Place(7), {}, None)
        self.assertEqual((analysis.operands, analysis.epoch), ({}, 3))


if __name__ == '__main__':
    unittest.main()
