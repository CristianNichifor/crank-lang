"""Transitive lifetime retention (liveness.effective_live) and the drop schedule
it drives. Prerequisite for allocation domains (docs/design/allocation-domains-design.md);
no arena runtime is involved or claimed.

Today's origins metadata is already flattened to storage roots for views, so the
multi-hop, diamond and cycle cases are exercised on metadata directly; the
schedule cases run the real pipeline and check where drop nodes land."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from tools.checks.conformance import checked
from crank_lang.semantics.liveness import effective_live
from crank_lang.semantics.origins import TEMPORARY, CONTEXT, EXPIRED


def metadata(**origins):
    """binding_info keyed by small integers; origins given as name -> tuple."""
    names = sorted(set(origins) | {r for rs in origins.values() for r in rs if isinstance(r, str)})
    ids = {n: i for i, n in enumerate(names)}
    info = {ids[n]: {'name': n} for n in names}
    for name, roots in origins.items():
        info[ids[name]]['origins'] = {ids[r] if isinstance(r, str) else r for r in roots}
    return SimpleNamespace(binding_info=info), ids


class ClosureTests(unittest.TestCase):
    def test_multi_hop_chain_is_followed_to_the_end(self):
        ir, i = metadata(d=('c',), c=('b',), b=('a',))
        self.assertEqual(effective_live(ir, {i['d']}), {i['d'], i['c'], i['b'], i['a']})
        self.assertEqual(effective_live(ir, {i['b']}), {i['b'], i['a']})

    def test_diamond_reaches_shared_root_once(self):
        ir, i = metadata(top=('left', 'right'), left=('base',), right=('base',))
        self.assertEqual(effective_live(ir, {i['top']}), set(i.values()))

    def test_cycles_terminate(self):
        ir, i = metadata(a=('b',), b=('c',), c=('a',), s=('s',), x=('s',))
        self.assertEqual(effective_live(ir, {i['a']}), {i['a'], i['b'], i['c']})
        # Read-only slice parameters are their own origin in real metadata.
        self.assertEqual(effective_live(ir, {i['x']}), {i['x'], i['s']})

    def test_input_and_metadata_are_not_mutated(self):
        ir, i = metadata(d=('c',), c=('b',), b=())
        before = {k: dict(v, origins=set(v.get('origins', ()))) for k, v in ir.binding_info.items()}
        live = frozenset({i['d']})
        arg = set(live)
        result = effective_live(ir, arg)
        self.assertEqual(arg, set(live))
        self.assertIsNot(result, arg)
        self.assertEqual(ir.binding_info, before)

    def test_unrelated_and_missing_origins(self):
        ir, i = metadata(v=('b',), b=(), c=())
        self.assertEqual(effective_live(ir, {i['v']}), {i['v'], i['b']})
        self.assertNotIn(i['c'], effective_live(ir, {i['v']}))
        self.assertEqual(effective_live(ir, set()), set())

    def test_sentinel_roots_pass_through_without_lookup(self):
        # Sentinels are not bindings; they must not be looked up or expanded,
        # and the closure must not invent bindings for them. (Current one-level
        # behaviour returns them as members; that contract is kept.)
        ir, i = metadata(v=(TEMPORARY, 'b'), b=(CONTEXT,), w=(EXPIRED,))
        self.assertEqual(effective_live(ir, {i['v']}), {i['v'], i['b'], TEMPORARY, CONTEXT})
        self.assertEqual(effective_live(ir, {i['w']}), {i['w'], EXPIRED})


    def test_unknown_nonnegative_ids_raise(self):
        # Root ruling: only negative sentinels are skipped; an unknown binding id
        # is a metadata bug and must not be silently retained.
        ir, i = metadata(v=('b',), b=())
        with self.assertRaises(KeyError):
            effective_live(ir, {99})
        bad, j = metadata(v=('b', 77), b=())
        with self.assertRaises(KeyError):
            effective_live(bad, {j['v']})

class ScheduleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.folder = Path(temp.name)

    def schedule(self, text, name='main'):
        path = self.folder / 'p.crk'
        path.write_text(text)
        ir = checked(path)
        fn = next(f for k, f in ir.functions.items() if k.endswith(name))
        out = []

        def walk(body, depth):
            for node in body:
                if node.kind == 'drop':
                    out.append(('drop', node.value))
                elif node.kind in ('bind', 'return', 'defer', 'if', 'while', 'for'):
                    out.append((node.kind, node.value if node.kind == 'bind' else depth))
                else:
                    out.append((node.kind, depth))
                for key in ('body', 'else'):
                    if key in node.attrs:
                        walk(node.attrs[key], depth + 1)
        walk(fn.children, 0)
        return out

    def drop_after(self, steps, owner):
        """Index of the statement the drop of `owner` follows."""
        return steps.index(('drop', owner)) - 1

    def test_owner_retained_through_view_of_view_then_dropped(self):
        steps = self.schedule("""import "base:mem"

error Error { include mem.Error }

fn main() -> Error!void {
    mut heap = system_allocator()
    let b = try buffer(u8, mut heap, 4)
    let c = try buffer(u8, mut heap, 2)
    let v = view(b)
    let w = v[1..3]
    print(c.len)
    print(w.len)
    print(1)
    return
}
""")
        # c is independent: dropped right after its own last use.
        self.assertEqual(steps[self.drop_after(steps, 'c')], ('expr', 0))
        self.assertLess(steps.index(('drop', 'c')), steps.index(('drop', 'b')))
        # b stays until w (a view of a view of b) is dead, then drops before print(1).
        b = steps.index(('drop', 'b'))
        self.assertEqual(steps[b - 1], ('expr', 0))
        self.assertEqual(steps[b + 1:], [('expr', 0), ('return', 0)])

    def test_owner_used_through_view_in_nested_block_drops_after_it(self):
        steps = self.schedule("""import "base:mem"

error Error { include mem.Error }

fn main() -> Error!void {
    mut heap = system_allocator()
    let b = try buffer(u8, mut heap, 4)
    let v = view(b)
    if v.len > 1 {
        print(v[0])
    }
    print(2)
    return
}
""")
        b = steps.index(('drop', 'b'))
        self.assertEqual(steps[b - 2:b], [('if', 0), ('expr', 1)])
        self.assertEqual(steps[b + 1:], [('expr', 0), ('return', 0)])

    def test_deferred_view_use_retains_owner_to_exit(self):
        steps = self.schedule("""import "base:mem"

error Error { include mem.Error }

fn show(s: []u8) -> void {
    print(s.len)
    return
}
fn main() -> Error!void {
    mut heap = system_allocator()
    let b = try buffer(u8, mut heap, 4)
    let c = try buffer(u8, mut heap, 1)
    let v = view(b)
    defer show(v)
    print(c.len)
    print(3)
    return
}
""")
        self.assertNotIn(('drop', 'b'), steps)
        self.assertIn(('drop', 'c'), steps)
        self.assertLess(steps.index(('drop', 'c')), steps.index(('return', 0)))

    def test_view_from_slice_returning_helper_retains_owner(self):
        steps = self.schedule("""import "base:mem"

error Error { include mem.Error }

fn middle(s: []u8) -> []u8 {
    return s[1..3]
}
fn main() -> Error!void {
    mut heap = system_allocator()
    let b = try buffer(u8, mut heap, 4)
    let m = middle(view(b))
    let n = middle(m)
    print(1)
    print(n.len)
    print(2)
    return
}
""")
        b = steps.index(('drop', 'b'))
        self.assertEqual(steps[b + 1:], [('expr', 0), ('return', 0)])
        self.assertEqual(sum(1 for s in steps[:b] if s == ('expr', 0)), 2)

    def test_view_of_mutably_aliased_element_retains_container(self):
        steps = self.schedule("""import "base:mem"

error Error { include mem.Error }

type Row { cells: Buffer(u8), n: i32 }
fn main() -> Error!void {
    mut heap = system_allocator()
    mut rows = try buffer_reserve(Row, mut heap, 2)
    try buffer_push(mut rows, Row {cells: try buffer(u8, mut heap, 2), n: 1})
    let c = try buffer(u8, mut heap, 1)
    let a = mut rows[0]
    let v = view(a.cells)
    print(c.len)
    print(v.len)
    print(1)
    return
}
""")
        rows = steps.index(('drop', 'rows'))
        self.assertLess(steps.index(('drop', 'c')), rows)
        self.assertEqual(steps[rows + 1:], [('expr', 0), ('return', 0)])

    def test_owners_dying_together_drop_in_reverse_binding_order(self):
        # Pins today's batch order (reverse binding id). It is correct only while
        # every root is declared before its dependents; owner-root metadata
        # must make it dependency-aware or reject the inversion.
        steps = self.schedule("""import "base:mem"

error Error { include mem.Error }

fn main() -> Error!void {
    mut heap = system_allocator()
    let a = try buffer(u8, mut heap, 1)
    let b = try buffer(u8, mut heap, 2)
    let c = try buffer(u8, mut heap, 3)
    print(a.len + b.len + c.len)
    print(0)
    return
}
""")
        drops = [s for s in steps if s[0] == 'drop']
        self.assertEqual(drops, [('drop', 'c'), ('drop', 'b'), ('drop', 'a')])
        first = steps.index(drops[0])
        self.assertEqual(steps[first - 1], ('expr', 0))
        self.assertEqual(steps[first + 3:], [('expr', 0), ('return', 0)])


if __name__ == '__main__':
    unittest.main()
