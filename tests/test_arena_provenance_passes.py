"""Skipping settled provenance passes leaves every result and diagnostic unchanged."""
import copy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.semantics import arena_provenance
from crank_lang.semantics.arena_provenance import ArenaProvenance, needs_arena_provenance, scc_order
from tools.checks.conformance import checked
from crank_lang.frontend.frontend import Fault

ROOT = Path(__file__).resolve().parent.parent


CHILDREN = 'mut children = try arena(mut heap, 512)'
LIST = 'mut list = try owned_list.with_capacity(Buffer(u8), mut slabs, 0)'
# The loop reads the list before the push that grows its provenance.
CARRIED = '''import "core:owned_list"
import "base:mem"

error Error { include mem.ArenaError }

fn main() -> Error!void {
    mut heap = system_allocator()
    mut slabs = try arena(mut heap, 1024)
    %s
    %s
    mut n = 0
    while n < 2 {
        assert_equal(list.storage.len, n as usize)
        mut child = try buffer_reserve(u8, mut children, 1)
        try owned_list.push(Buffer(u8), mut list, move child)
        n += 1
    }
    return
}'''
LEAK = '''import "base:mem"

error Error { include mem.ArenaError }

fn make(a: mut Arena) -> Error!Buffer(u8) { return try buffer_reserve(u8, mut a, 1) }
fn leak() -> Error!Buffer(u8) {
    mut heap = system_allocator()
    mut a = try arena(mut heap, 64)
    mut n = 0
    while n < 2 {
        let b = try make(mut a)
        if n == 1 { return move b }
        n += 1
    }
    return try buffer(u8, mut heap, 1)
}
fn main() { let unused = leak() }'''


class Confirming(ArenaProvenance):
    """The reference: every fixed point is confirmed by a replayed pass, and
    every function is enforced in a separate run after its summary converges."""
    skip_settled_passes = False
    fold_enforcement = False


class Differential:
    """Runs the reference on a copy of each analyzed program and compares."""

    def __init__(self):
        self.runs = self.reference_passes = self.passes = self.replays = self.faults = 0
        self.function_runs = self.reference_function_runs = 0
        self.mismatches = []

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
        reference = Confirming(twin)
        _, expected = self.outcome(reference, twin)
        analysis = ArenaProvenance(ir)
        fault, found = self.outcome(analysis, ir)
        self.runs += 1
        self.reference_passes += reference.passes
        self.passes += analysis.passes
        self.replays += analysis.replays
        self.function_runs += analysis.function_runs
        self.reference_function_runs += reference.function_runs
        self.faults += fault is not None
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


class SettledPassTests(unittest.TestCase):
    def test_corpus_and_reject_fixtures_match_the_confirming_reference(self):
        paths = sorted([*ROOT.glob('tests/pass/*.crk'), *ROOT.glob('tests/reject/*.crk'),
                        *ROOT.glob('examples/*.crk'), ROOT / 'examples/compiler-workload/main.crk'])
        with Differential() as differential:
            for path in paths:
                try:
                    checked(path)
                except Fault:
                    pass
                except Exception:
                    continue
        self.assertEqual(differential.mismatches, [])
        self.assertGreaterEqual(differential.runs, 20)
        self.assertGreaterEqual(differential.faults, 2)
        self.assertLess(differential.passes, differential.reference_passes)
        # Some passes read a binding that changes later and must be replayed.
        self.assertGreater(differential.replays, 0)
        # Enforcement is folded into each nonrecursive function's only run.
        self.assertLess(differential.function_runs, differential.reference_function_runs)

    def test_loop_carried_store_is_replayed(self):
        with Differential() as differential:
            compile_source(CARRIED % (CHILDREN, LIST))
        self.assertEqual(differential.mismatches, [])
        self.assertEqual(differential.runs, 1)
        self.assertGreater(differential.replays, 0)
        self.assertLess(differential.passes, differential.reference_passes)

    def test_rejections_inside_loops_keep_their_diagnostic(self):
        with Differential() as differential:
            for source in (CARRIED % (LIST, CHILDREN), LEAK):
                with self.assertRaises(Fault) as caught:
                    compile_source(source)
                self.assertEqual(caught.exception.diagnostic.code, 'E172')
        self.assertEqual(differential.mismatches, [])
        self.assertEqual(differential.runs, 2)
        self.assertEqual(differential.faults, 2)


class ScheduleTests(unittest.TestCase):
    def test_components_run_callees_first_in_definition_order(self):
        analysis = ArenaProvenance.__new__(ArenaProvenance)
        analysis.ir = SimpleNamespace(functions=dict.fromkeys(['main', 'left', 'right', 'leaf']))
        graph = {'main': {'right', 'left'}, 'left': {'right', 'leaf'}, 'right': {'left'}, 'leaf': set()}
        self.assertEqual(scc_order(analysis.ir.functions, graph), [['leaf'], ['left', 'right'], ['main']])


if __name__ == '__main__':
    unittest.main()
