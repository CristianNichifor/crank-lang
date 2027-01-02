"""The private session snapshot restores mutable IR with less record handling."""
from pathlib import Path
import pickletools
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Node, Token, Ty
from crank_lang.frontend.modules import compile_path
from crank_lang.incremental import record_pickle
from crank_lang.incremental.semantic_session import _RelocatableSnapshot, _Snapshot
from crank_lang.ir.ir import lower
from crank_lang.semantics.affine import Affine


SHARED = (Ty, Affine)


def operations(snapshot):
    return [op.name for op, _, _ in pickletools.genops(snapshot.data)]


class SnapshotRecordTests(unittest.TestCase):
    def test_return_copy_builds_fewer_record_states_and_matches_fresh_ir(self):
        with TemporaryDirectory() as folder:
            entry = Path(folder) / 'main.crk'
            entry.write_text('type Pair { left: i32, right: i32 }\n'
                             'fn main() -> i32 { let pair = Pair { left: 7, right: 9 } return pair.left + pair.right }\n')
            ir = lower(compile_path(entry)[1])
            with patch.object(record_pickle, 'record_reducers', return_value={}):
                named = _Snapshot(ir, SHARED)
            compact = _Snapshot(ir, SHARED)
            expected = lower(compile_path(entry)[1]).dump()
        old, new = operations(named), operations(compact)
        self.assertGreater(old.count('BUILD') - new.count('BUILD'), 10)
        self.assertEqual(old.count('BUILD') - new.count('BUILD'),
                         old.count('EMPTY_DICT') - new.count('EMPTY_DICT'))
        self.assertLess(len(new), len(old))
        self.assertLess(len(compact.data), len(named.data))
        self.assertEqual(named.thaw().dump(), expected)
        first = compact.thaw()
        self.assertEqual(first.dump(), expected)
        self.assertIs(first.functions['main'], next(node for node in first.program.children
                                                   if node.kind == 'fn' and node.value == 'main'))
        first.functions['main'].token.line = 100
        first.functions['main'].children.clear()
        ir.program.children.clear()
        self.assertEqual(compact.thaw().dump(), expected)

    def test_paths_relocate_and_typed_aliases_and_cycles_survive(self):
        base = Path('/original')
        moved = Path('/moved')
        a, b = str(base / 'a.crk'), str(base / 'b.crk')
        token = Token('name', 'x', 0, 1, 1, 1, a)
        other = Token('name', 'y', 2, 3, 1, 3, b)
        other.made_at = token
        ty, length = Ty('u8'), Affine(2, (('n', 1),))
        leaf = Node('name', token, 'x', attrs={'type': ty, 'length': length})
        parent = Node('block', other, children=[leaf, leaf], attrs={'token': token})
        leaf.attrs['parent'] = parent
        snapshot = _RelocatableSnapshot(parent, SHARED, ((a, 'lib', 'a.crk'), (b, 'lib', 'b.crk')),
                                        (('lib', str(base)),))
        self.assertEqual(operations(snapshot).count('BUILD'), 1)  # extra made_at
        copy = snapshot.thaw_at((('lib', str(moved)),))
        self.assertEqual(copy.token.file, str(moved / 'b.crk'))
        self.assertEqual(copy.token.made_at.file, str(moved / 'a.crk'))
        self.assertIs(copy.children[0], copy.children[1])
        self.assertIs(copy.token.made_at, copy.children[0].token)
        self.assertIs(copy.attrs['token'], copy.children[0].token)
        self.assertIs(copy.children[0].attrs['type'], ty)
        self.assertIs(copy.children[0].attrs['length'], length)
        self.assertIs(copy.children[0].attrs['parent'], copy)
        copy.children[0].attrs.clear()
        copy.attrs['token'].file = 'mutated'
        fresh = snapshot.thaw()
        self.assertIs(fresh.children[0].attrs['parent'], fresh)
        self.assertEqual(fresh.token.made_at.file, a)
        self.assertEqual(parent.token.file, b)

    def test_each_relocated_file_loads_once_for_plain_tokens_and_isolated_hits(self):
        names = ('left.crk', 'right.crk')
        located = tuple((str(Path('original') / name), 'lib', name) for name in names)
        roots = (('lib', 'original'),)
        tokens = [Token('name', 'x', i, i + 1, 1, i + 1, located[i % 2][0]) for i in range(128)]
        snapshot = _RelocatableSnapshot(tokens, SHARED, located, roots)
        self.assertEqual(operations(snapshot).count('BINPERSID'), 2)
        loaded = snapshot.thaw_at((('lib', 'new'),))
        self.assertEqual([token.file for token in loaded],
                         [str(Path('new') / names[i % 2]) for i in range(len(tokens))])
        self.assertIs(loaded[0].file, loaded[2].file)
        loaded[0].file = 'changed'
        self.assertEqual(loaded[2].file, str(Path('new') / names[0]))
        self.assertEqual(snapshot.thaw(), tokens)

    def test_dynamic_fields_shared_lists_and_reordered_state_survive(self):
        token = Token('name', 'v', 0, 1, 1, 1, 'source')
        node = Node('block', token)
        node.pending = node.children
        node.pending.append(node)
        peer = Node('block', token, children=node.children, attrs=node.attrs)
        del peer.value
        peer.value = node
        node.attrs['peer'] = peer
        snapshot = _Snapshot([node, peer, node], SHARED)
        self.assertEqual(operations(snapshot).count('BUILD'), 2)
        node.pending.clear()
        node.attrs.clear()
        for _ in range(2):
            first, second, again = snapshot.thaw()
            self.assertIs(first, again)
            self.assertIs(first, first.pending[0])
            self.assertIs(first, second.value)
            self.assertIs(second, first.attrs['peer'])
            self.assertIs(first.attrs, second.attrs)
            self.assertIs(first.pending, second.children)
            self.assertIs(first.token, second.token)
            self.assertEqual(list(vars(second)), list(vars(peer)))
            first.pending.clear()
            first.attrs.clear()

    def test_direct_constructor_cycles_retain_relocatable_bytes(self):
        for through_tuple in (False, True):
            with self.subTest(through_tuple=through_tuple):
                root = Node('block', Token('id', 'x', 0, 1, 1, 1, 'source'))
                root.value = (root, Ty('i32')) if through_tuple else root
                snapshot = _RelocatableSnapshot([root, root], SHARED, (('source', 'lib', 'm.crk'),),
                                                (('lib', 'old'),))
                self.assertIsInstance(snapshot.data, bytes)
                copy, alias = snapshot.thaw_at((('lib', 'new'),))
                self.assertIs(copy, alias)
                self.assertIs(copy.value[0] if through_tuple else copy.value, copy)
                if through_tuple:
                    self.assertIs(copy.value[1], root.value[1])
                self.assertEqual(copy.token.file, str(Path('new/m.crk')))
                copy.value = None
                fresh = snapshot.thaw()[0]
                self.assertIs(fresh.value[0] if through_tuple else fresh.value, fresh)
