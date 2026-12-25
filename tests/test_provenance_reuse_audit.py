"""Every reused operand value in arena provenance equals a repeated evaluation.

test_serial_provenance.py compares whole runs with the re-evaluating reference.
Here each reuse is checked where it happens: the operand is evaluated again
with reuse off, and neither its value nor any analysis state may differ, nor
may a diagnostic appear. The programs put a store, a branch, a call that
stores, a rejection and a recursive component between the evaluations of a
nested ref argument.
"""
import copy
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.semantics.arena_provenance import ArenaProvenance
from tests.test_serial_provenance import Counted, Differential, compile_source

HEAD = '''import "base:mem"

error Error { include mem.ArenaError }

type Cell { n: usize }

fn pick(c: ref Cell) -> usize { return c.n }
fn keep(list: mut Buffer(Buffer(u8)), item: Buffer(u8)) -> Error!usize {
    try buffer.push(mut list, move item)
    return 0
}
fn count(list: ref Buffer(Buffer(u8))) -> usize { return list.len }
fn show(n: usize) { print(n) }
'''
MAIN = '''
fn main() -> Error!void {
    mut heap = system_allocator()
    mut a = try arena(mut heap, 256)
    %s
    let cells = [2]Cell { Cell { n: 1 }, Cell { n: 0 } }
%s
    return
}
'''
LISTED = 'mut b = try arena(mut heap, 256)\n    mut list = try buffer.reserve(Buffer(u8), mut a, 4)'
# The destination owner is made before the arena its new element comes from.
MISORDERED = 'mut list = try buffer.reserve(Buffer(u8), mut a, 4)\n    mut b = try arena(mut heap, 256)'
STORES = 'pick(ref cells[try keep(mut list, try buffer.reserve(u8, mut b, 1))])'
READS = 'pick(ref cells[pick(ref cells[count(ref list) % 2])])'


def program(body, setup=LISTED, extra=''):
    return HEAD + extra + MAIN % (setup, body)


# The index of a ref argument stores into the list the next argument reads.
MUTATION = program(f'    print({STORES})\n    print({READS})\n    print(pick(ref cells[{STORES}]), {READS})')
# One arm stores, the other only reads; the loop replays both.
BRANCH = program(f'''    mut n: usize = 0
    while n < 3 {{
        if {READS} == 0 {{
            print({STORES})
        }} else {{
            print({READS})
        }}
        n += 1
    }}''')
# The summary of walk grows while its own nested ref arguments are analyzed.
RECURSION = program('    print(try walk(mut list, mut b, cells, 2))', extra='''
fn walk(list: mut Buffer(Buffer(u8)), a: mut Arena, cells: []Cell, depth: usize) -> Error!usize {
    if depth == 0 { return pick(ref cells[0]) }
    try buffer.push(mut list, try buffer.reserve(u8, mut a, 1))
    return pick(ref cells[pick(ref cells[try walk(mut list, mut a, cells, depth - 1)])])
}
''')
DEFERRED = program(f'    defer show(pick(ref cells[pick(ref cells[0])]))\n    print({READS})')
# Rejected in a store two ref arguments deep.
ORDER_FAULT = program(f'    print(pick(ref cells[{STORES}]))', setup=MISORDERED)
# The same nested read is accepted as a statement and rejected in a defer.
DEFER_FAULT = program(f'    print({READS})\n    defer show({READS})')
ACCEPTED = {'mutation': MUTATION, 'branch': BRANCH, 'recursion': RECURSION, 'deferred': DEFERRED}
REJECTED = {
    'order': (ORDER_FAULT, 21, 'Stored Arena dependencies must precede and outlive their destination owner'),
    'defer': (DEFER_FAULT, 22, 'Deferred operations cannot carry Arena or rooted storage'),
}


class Audited(Counted):
    """Each reuse is followed by a full repeat of the evaluation it stands for."""
    def __init__(self, ir):
        super().__init__(ir)
        self.violations, self.hits = [], 0

    def state(self):
        return copy.deepcopy((self.values, self.aliases, vars(self.found), self.read, self.stale, self.tick,
                              self.epoch, self.defer_mode, sorted(self.operands), dict(self.call_allocators),
                              dict(self.call_reads), dict(self.received), self.sources, sorted(((caller, *passed) for caller, found in self.passed_at.items() for passed in found), key=repr)))

    def operand(self, node):
        known = self.operands.get(id(node)) if self.reuse_operands else None
        if known is None: return super().operand(node)
        self.hits += 1
        before, attrs = self.state(), repr(sorted(node.attrs.items(), key=lambda item: item[0]))
        self.reuse_operands = False
        try:
            again = self.expr(node)
            if again != known: self.violations.append(('value', node.token.line, known, again))
        except Fault as fault:
            self.violations.append(('fault', node.token.line, fault.diagnostic.message))
        finally:
            self.reuse_operands = True
        if self.state() != before: self.violations.append(('state', node.token.line))
        if repr(sorted(node.attrs.items(), key=lambda item: item[0])) != attrs:
            self.violations.append(('attrs', node.token.line))
        return known


class KeepsAcrossStores(Audited):
    """A broken reuse for the audit to refuse: a store forgets nothing."""

    def store(self, location, pv, node, ty=None):
        kept, epoch = self.operands, self.epoch
        super().store(location, pv, node, ty)
        if location is not None and self.reuse_operands: self.operands, self.epoch = kept, epoch


class Run(Differential):
    """The reference against a chosen analysis, keeping the analysis for inspection."""

    def __init__(self, analysis=Audited):
        super().__init__()
        self.analysis, self.made = analysis, []

    def analyze(self, ir):
        made, analysis = self.made, self.analysis

        class Kept(analysis):
            def __init__(self, ir):
                super().__init__(ir)
                made.append(self)
        import tests.test_serial_provenance as serial
        original, serial.Counted = serial.Counted, Kept
        try:
            return super().analyze(ir)
        finally:
            serial.Counted = original


def run(source, analysis=Audited):
    fault = None
    with Run(analysis) as differential:
        try:
            compile_source(source)
        except Fault as raised:
            fault = raised
    return differential, fault


class ReuseAuditTests(unittest.TestCase):
    def test_each_reuse_equals_a_repeated_evaluation(self):
        for name, source in ACCEPTED.items():
            with self.subTest(name):
                differential, fault = run(source)
                self.assertIsNone(fault)
                self.assertEqual(differential.mismatches, [])
                self.assertEqual([analysis.violations for analysis in differential.made], [[]])
                self.assertGreater(differential.made[0].hits, 0)
                self.assertEqual((differential.passes, differential.replays),
                                 (differential.reference_passes, differential.reference_replays))

    def test_rejections_keep_code_place_and_message(self):
        for name, (source, line, message) in REJECTED.items():
            with self.subTest(name):
                differential, fault = run(source)
                self.assertEqual(differential.mismatches, [])
                self.assertEqual(differential.faults, 1)
                self.assertEqual([analysis.violations for analysis in differential.made], [[]])
                self.assertEqual((fault.diagnostic.code, fault.diagnostic.token.line, fault.diagnostic.message),
                                 ('E172', line, message))

    def test_reuse_only_removes_evaluations(self):
        for name, source in ACCEPTED.items():
            with self.subTest(name):
                differential, _ = run(source, Counted)
                self.assertEqual(differential.mismatches, [])
                self.assertLess(differential.evaluations, differential.reference_evaluations)

    def test_the_audit_refuses_a_value_kept_across_a_store(self):
        """An operand that stores would store again when repeated: only the sound reuse evaluates it twice."""
        for name in ('mutation', 'branch', 'recursion'):
            with self.subTest(name):
                broken, _ = run(ACCEPTED[name], KeepsAcrossStores)
                self.assertTrue(any(violation[0] == 'state' for violation in broken.made[0].violations))

    def test_a_fault_leaves_no_value_for_the_next_run(self):
        """enforced() reruns a rejected function without enforcement: function() starts it empty."""
        differential, fault = run(ORDER_FAULT)
        self.assertIsNotNone(fault)
        analysis = differential.made[0]
        self.assertFalse(analysis.enforce)
        analysis.operands, analysis.epoch = {1: None}, 9
        analysis.function(analysis.ir.functions[analysis.function_node.value])
        self.assertNotIn(1, analysis.operands)

    def test_the_reference_switch_is_a_class_default(self):
        self.assertTrue(ArenaProvenance.reuse_operands)


if __name__ == '__main__':
    unittest.main()
