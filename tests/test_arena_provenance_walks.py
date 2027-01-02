"""Arena provenance walks less and decides the same.

Each shortcut is held against the form it replaces: walk() against the
copying walk, contains_arena() against its full search, index_scope() against
the two-key loop, and the whole analysis against a reference that takes every
place again and asks every node for ownership. A place handed to address() is
also taken again where it is used, and must be the same place.
"""
import copy
import dataclasses
import unittest
from pathlib import Path
from unittest.mock import patch

from crank_lang.frontend import frontend
from crank_lang.frontend.frontend import Fault, Ty, VOID, expression_children
from crank_lang.ir.ir import lower
from crank_lang.semantics import arena_provenance
from crank_lang.semantics.arena_provenance import (ALLOCATOR_INTRINSICS, ARENA_INTRINSICS, AUTHORITY_TYPES, ArenaProvenance,
                                                   all_atoms, contains_arena, needs_arena_provenance, walk)
from crank_lang.semantics.ownership import owns
from tests.test_provenance_reuse_audit import ACCEPTED, HEAD, MAIN, REJECTED, program
from tests.test_serial_provenance import CARRIED, CORPUS, LEAK, Differential, compile_source
from tools.checks.conformance import checked

ROOT = Path(__file__).resolve().parent.parent
PUSH = 'try keep(mut %s, try buffer.reserve(u8, mut b, 1))'
# The arena is made in a block that ends before the list it is stored into.
INNER_ARENA = HEAD + MAIN % ('mut list = try buffer.reserve(Buffer(u8), mut a, 4)', '''    if cells[0].n == 1 {
        mut b = try arena(mut heap, 256)
        print(%s)
    }''' % (PUSH % 'list'))
# The destination is made in an else block inside the scope of its arena.
INNER = '''    if cells[0].n == 0 {
        print(cells[1].n)
    } else {
        mut inner = try buffer.reserve(Buffer(u8), mut a, 4)
        print(%s)%s
    }'''
INNER_OWNER = HEAD + MAIN % ('mut b = try arena(mut heap, 256)', INNER % (PUSH % 'inner', ''))
INNER_LOOP = HEAD + MAIN % ('mut b = try arena(mut heap, 256)', INNER % (PUSH % 'inner', '\n        for item in inner { print(item.len) }'))
PROGRAMS = {**ACCEPTED, 'carried': CARRIED, 'inner owner': INNER_OWNER, 'inner loop': INNER_LOOP}
FAULTS = {**{name: (source, message) for name, (source, _, message) in REJECTED.items()},
          'leak': (LEAK, 'Returned storage cannot outlive its local Arena'),
          'inner arena': (INNER_ARENA, 'Stored Arena dependencies must precede and outlive their destination owner')}


def copying_walk(node):
    """walk() as it was: a copied operand list and two block lookups for every node."""
    pending = [node]
    while pending:
        item = pending.pop()
        yield item
        pending.extend(reversed(list(expression_children(item))))
        for key in ('body', 'else'):
            pending.extend(reversed(item.attrs.get(key, ())))


def searched(ty, records):
    """contains_arena() without its answer for a type that has no parts."""
    seen, pending = set(), [ty]
    while pending:
        item = pending.pop()
        if item.name in AUTHORITY_TYPES: return True
        if item in seen: continue
        seen.add(item)
        if item.elem is not None: pending.append(item.elem)
        pending.extend(item.args)
        declaration = records.get(item.name)
        if declaration: pending.extend(f.attrs['type'] for f in declaration.children)
    return False


class Reference(ArenaProvenance):
    """The analysis as it was: every place taken again, every node asked for ownership, absent blocks entered."""

    skip_unused_places = False

    def index_scope(self, body, scope):
        for index, node in enumerate(body):
            if node.kind == 'bind':
                self.scope_of[node.attrs['binding']] = scope
                self.nodes[node.attrs['binding']] = node
            elif node.kind == 'destructure':
                for binding in node.attrs['bindings']:
                    self.scope_of[binding.attrs['binding']] = scope
                    self.nodes[binding.attrs['binding']] = binding
            elif node.kind == 'for':
                self.scope_of[node.attrs['binding']] = scope + (index, 'body')
                self.nodes[node.attrs['binding']] = node
            for key in ('body', 'else'):
                self.index_scope(node.attrs.get(key, ()), scope + (index, key))

    def address(self, node, location=None):
        return super().address(node)

    def expr(self, node, arena_operand=False, constructor=False):
        value = self._expr(node, arena_operand, constructor)
        if self.enforce and owns(node.attrs.get('resolved', VOID), self.ir.records):
            roots = self.concrete_roots(all_atoms(value.pv))
            if roots and node.kind not in {'name', 'member', 'index', 'enum_borrow'}:
                node.attrs['arena_value_roots'] = sorted(set(node.attrs.get('arena_value_roots', ())) | roots)
        return value


class Audited(ArenaProvenance):
    """Takes each handed place again where address() uses it, and counts the work."""

    def __init__(self, ir):
        self.handed = self.aliased = 0
        self.violations, self.blocks, self.scopes = [], [], []
        super().__init__(ir)

    def index_scope(self, body, scope):
        self.scopes.append(body)
        super().index_scope(body, scope)

    def block(self, body):
        self.blocks.append(body)
        super().block(body)

    def alias(self, identity, location):
        self.aliased += 1
        super().alias(identity, location)

    def address(self, node, location=arena_provenance._UNSET):
        if location is not arena_provenance._UNSET:
            self.handed += 1
            before = copy.deepcopy((self.values, self.aliases, self.read))
            again = self.place(node)
            if again != location: self.violations.append(('place', node.token.line, location, again))
            if before != (self.values, self.aliases, self.read): self.violations.append(('state', node.token.line))
        return super().address(node, location)


class Compared(Differential):
    """Runs the reference on a copy of each analyzed program and compares all facts and the diagnostic."""

    def __init__(self):
        super().__init__()
        self.made, self.present, self.indexed = [], [], {}

    def analyze(self, ir):
        if not needs_arena_provenance(ir): return
        twin = copy.deepcopy(ir)
        reference = Reference(twin)
        _, expected = self.outcome(reference, twin)
        # A function is entered for its body; every other entry is a block some node holds.
        self.present = [fn.children for fn in ir.functions.values()] + [
            node.attrs[key] for fn in ir.functions.values() for node in walk(fn) for key in ('body', 'else') if key in node.attrs]
        analysis = Audited(ir)
        self.indexed = {'scopes': (analysis.scope_of, reference.scope_of),
                        'nodes': ({k: v.token for k, v in analysis.nodes.items()}, {k: v.token for k, v in reference.nodes.items()})}
        fault, found = self.outcome(analysis, ir)
        self.runs += 1
        self.made.append(analysis)
        if found != expected: self.mismatches.append((expected[:4], found[:4]))
        if fault is not None: raise fault


def run(source=None, path=None):
    fault = None
    with Compared() as compared:
        try:
            compile_source(source) if path is None else checked(path)
        except Fault as raised:
            fault = raised
    return compared, fault


def compiled(source):
    """The lowered program, before the analysis runs."""
    seen = []
    with patch.object(arena_provenance, 'analyze_arena_provenance', seen.append):
        try:
            compile_source(source)
        except Fault:
            pass
    return seen[0]


class WalkTests(unittest.TestCase):
    def test_walk_keeps_the_order_of_the_copying_walk(self):
        fields = calls = 0
        for name, source in {**PROGRAMS, 'inner arena': INNER_ARENA}.items():
            with self.subTest(name):
                ir = compiled(source)
                for fn in ir.functions.values():
                    found, expected = list(walk(fn)), list(copying_walk(fn))
                    self.assertEqual([id(node) for node in found], [id(node) for node in expected])
                    fields += sum(bool(node.attrs.get('fields')) for node in found)
                    calls += sum(node.kind == 'call' for node in found)
        self.assertGreater(fields, 0)
        self.assertGreater(calls, 0)

    def test_walk_reads_a_node_after_its_consumer_ran(self):
        """A consumer may replace the operands of the node it was just given."""
        fn = next(iter(compiled(PROGRAMS['mutation']).functions.values()))
        for stepper in (walk, copying_walk):
            twin = copy.deepcopy(fn)
            seen = []
            for node in stepper(twin):
                seen.append(node.kind)
                if node.kind == 'return': node.children = []
            self.assertEqual(seen, [n.kind for n in copying_walk(twin)])

    def test_walk_asks_for_operands_only_where_a_node_leaves_some_out(self):
        fn = max(compiled(PROGRAMS['mutation']).functions.values(), key=lambda fn: sum(1 for _ in copying_walk(fn)))
        nodes = list(copying_walk(fn))
        with patch.object(arena_provenance, 'expression_children', wraps=frontend.expression_children) as asked:
            self.assertEqual(len(list(walk(fn))), len(nodes))
        self.assertEqual(asked.call_count, sum(node.kind == 'call' or bool(node.attrs.get('fields')) for node in nodes))
        self.assertLess(asked.call_count, len(nodes))


class TypeTests(unittest.TestCase):
    def test_a_type_without_parts_is_answered_as_by_the_search(self):
        ir = compiled(PROGRAMS['carried'])
        types = {Ty(name) for name in (*AUTHORITY_TYPES, 'u8', 'bool', 'void', 'Missing', *ir.records)}
        for fn in ir.functions.values():
            for node in walk(fn):
                types |= {ty for ty in (node.attrs.get('resolved'), node.attrs.get('type')) if type(ty) is Ty}
        types |= {f.attrs['type'] for record in ir.records.values() for f in record.children}
        types |= {Ty('buffer', elem=ty) for ty in list(types)} | {Ty('array', elem=Ty('Arena'), size=2)}
        self.assertTrue(any(ty.name in ir.records for ty in types))
        for records in (ir.records, {}):
            for ty in types:
                self.assertIs(contains_arena(ty, records), searched(ty, records), ty)

    def test_the_sets_built_once_hold_what_each_call_built(self):
        self.assertEqual(arena_provenance._SOURCED_INTRINSICS, ALLOCATOR_INTRINSICS - {'system_allocator', 'allocator_of'})
        self.assertEqual(arena_provenance._CHANGING_INTRINSICS,
                         frontend.BUFFER_MUTATION_INTRINSICS | frontend.BYTE_BUILDER_MUTATION_INTRINSICS | ARENA_INTRINSICS
                         | ALLOCATOR_INTRINSICS | {'byte_builder.with_capacity_in', 'slab_push', 'slab_reserve', 'slab_clear'})
        self.assertEqual(arena_provenance._PLACE_KINDS, {'name', 'member', 'index', 'enum_borrow'})


class AnalysisTests(unittest.TestCase):
    def test_allocator_free_summaries_index_only_reachable_memory_bodies(self):
        _, _, checker, diagnostics = frontend.compile_source("""pub fn pick(a: []u8, b: []u8) -> []u8 { return choose(a, b) }
fn choose(a: []u8, b: []u8) -> []u8 { let selected = b return selected }
pub fn plain(x: i32) -> i32 { return x + 1 }
fn unused(x: []u8) -> []u8 { return x }
fn main() {}
""")
        self.assertEqual(diagnostics, [])
        ir = lower(checker)
        self.assertFalse(needs_arena_provenance(ir))
        reference = ArenaProvenance(copy.deepcopy(ir))
        reference.run()
        indexed = []
        original = ArenaProvenance.index_scope

        def count(analysis, body, scope):
            if len(scope) == 1: indexed.append(scope[0])
            original(analysis, body, scope)

        with patch.object(ArenaProvenance, 'index_scope', count):
            summaries = arena_provenance.summaries_without_allocators(ir, ['pick', 'plain'])
        self.assertCountEqual(indexed, ['pick', 'choose'])
        self.assertTrue(summaries['pick'].return_backing)
        for name in ('pick', 'choose', 'plain'):
            self.assertEqual(summaries[name], dataclasses.replace(reference.summaries[name], checked=False))

    def test_default_allocation_keeps_only_its_scalar_callers_and_memory_bodies(self):
        from types import SimpleNamespace
        _, _, checker, diagnostics = frontend.compile_source("""fn leaf(x: i32) -> i32 {
    mut heap = system_allocator()
    let bytes = buffer(u8, mut heap, 4) catch return 0
    return x
}
fn adjust(x: i32) -> i32 { return leaf(x) }
pub fn invoke(x: i32) -> i32 { return adjust(increment(x)) }
fn increment(x: i32) -> i32 { return x + 1 }
pub fn unrelated(x: i32) -> i32 { return increment(x) }
pub fn pick(x: []u8) -> []u8 { return x }
""")
        self.assertEqual(diagnostics, [])
        names = ['invoke', 'unrelated', 'pick']
        indexed = []
        original = ArenaProvenance.index_scope

        def count(analysis, body, scope):
            if len(scope) == 1: indexed.append(scope[0])
            original(analysis, body, scope)

        def observe(ir, provenance, brands):
            self.assertIsNone(provenance)
            reference = ArenaProvenance(copy.deepcopy(ir))
            reference.run()
            self.assertTrue(reference.summaries['invoke'].allocates_from)
            indexed.clear()
            with patch.object(ArenaProvenance, 'index_scope', count):
                summaries = arena_provenance.summaries_without_allocators(ir, names)
            self.assertCountEqual(indexed, ['invoke', 'adjust', 'leaf', 'pick'])
            for name in names + ['adjust', 'increment']:
                self.assertEqual(summaries[name], dataclasses.replace(reference.summaries[name], checked=False))

        ir = lower(checker, _observe=observe)
        # The same effect now reaches the caller exclusively through an import.
        leaf = ir.functions['leaf']
        memory = arena_provenance.summaries_without_allocators(ir, ['leaf'])['leaf']
        leaf.children = []
        ir.imported['leaf'] = SimpleNamespace(memory=memory)
        self.assertFalse(needs_arena_provenance(ir))
        observe(ir, None, None)

    def check(self, compared):
        self.assertEqual(compared.mismatches, [])
        self.assertEqual(compared.runs, 1)
        analysis = compared.made[0]
        self.assertEqual(analysis.violations, [])
        for name, (found, expected) in compared.indexed.items(): self.assertEqual(found, expected, name)
        return analysis

    def test_value_arguments_do_not_rebuild_places(self):
        class Counted(ArenaProvenance):
            visits = 0

            def place(self, node):
                self.visits += 1
                return super().place(node)

        # Direct, projected and nested arguments. The helper also has a
        # borrowed argument whose backing still needs address evaluation.
        source = program('    show(combine(cells[0].n, pick(ref cells[1]), ref cells[0]))',
                         extra='fn combine(a: usize, b: usize, c: ref Cell) -> usize { return a + b + c.n }')
        ir = compiled(source)
        twin = copy.deepcopy(ir)
        reference, current = Counted(twin), Counted(ir)
        reference.skip_unused_places = False
        expected = Differential.outcome(reference, twin)
        self.assertIsNone(expected[0])
        self.assertEqual(Differential.outcome(current, ir), expected)
        self.assertEqual(current.summaries, reference.summaries)
        self.assertEqual((current.passes, current.replays), (reference.passes, reference.replays))
        self.assertGreater(current.visits, 0)
        self.assertGreaterEqual(reference.visits - current.visits, 4)

    def test_accepted_programs_keep_every_fact(self):
        handed = 0
        for name, source in PROGRAMS.items():
            with self.subTest(name):
                compared, fault = run(source)
                self.assertIsNone(fault)
                handed += self.check(compared).handed
        self.assertGreater(handed, 0)

    def test_rejections_keep_code_place_and_message(self):
        for name, (source, message) in FAULTS.items():
            with self.subTest(name):
                compared, fault = run(source)
                self.check(compared)  # the reference raised the same code, message, token and hint
                self.assertEqual((fault.diagnostic.code, fault.diagnostic.message), ('E172', message))

    def test_aliases_and_scopes_of_corpus_programs(self):
        aliased = 0
        for name in CORPUS[:3]:
            with self.subTest(name):
                compared, fault = run(path=ROOT / name)
                self.assertIsNone(fault)
                analysis = self.check(compared)
                aliased += analysis.aliased
                self.assertGreater(len(analysis.scope_of), 0)
        self.assertGreater(aliased, 0)

    def test_only_present_blocks_are_entered(self):
        """Each block a node holds is entered, however often a pass repeats: never the stand-in for an absent one."""
        for name in ('inner owner', 'inner loop'):
            with self.subTest(name):
                compared, _ = run(PROGRAMS[name])
                analysis = compared.made[0]
                present = {id(body) for body in compared.present}
                self.assertGreater(len(present), len(analysis.ir.functions) + 1)
                self.assertEqual({id(body) for body in analysis.blocks}, present)
                self.assertEqual(sorted(id(body) for body in analysis.scopes), sorted(present))  # each scope once

    def test_a_kept_answer_still_rejects_a_later_declaration(self):
        """A fresh hosted arena may be returned, and the answer kept for its type refuses the parameter after it."""
        ir = compiled(PROGRAMS['recursion'])
        local = [fn for fn in ir.functions.values() if fn.value not in ir.imported and fn.attrs['params']]
        factory, taker = next(fn for fn in local if fn.attrs['return'].name == 'error'), local[-1]
        self.assertIsNot(factory, taker)
        hosted = dataclasses.replace(factory.attrs['return'], elem=Ty('Arena'))
        self.assertTrue(searched(hosted, ir.records))
        factory.attrs['return'] = hosted
        param = taker.attrs['params'][-1]
        param.attrs['type'] = dataclasses.replace(hosted)  # equal, not the same object
        with self.assertRaises(Fault) as raised:
            ArenaProvenance(ir).run()
        diagnostic = raised.exception.diagnostic
        self.assertEqual((diagnostic.code, diagnostic.message), ('E172', 'Arena parameters must be direct mutable borrows'))
        self.assertIs(diagnostic.token, param.token)


if __name__ == '__main__':
    unittest.main()
