"""The session parse cache writes plain Token and Node records by position.

The bytes must load to the tree the inherited frozen form loads: the same
records, attribute order, sharing and immutable identities. A request's tree
stays private, a changed text still replaces its path's entry, and diagnostics
that point into a reused tree are those of a compilation without the cache.
"""
import copy
from pathlib import Path
import pickletools
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

SOURCE = '''
type Pair(comptime T: Type) { left: T, right: T }
error Bad { Empty = "empty input" }

fn total(values: []i32) -> Bad!i32 {
    if values.len == 0 { fail Bad.Empty }
    mut sum: i32 = 0
    for value in values { sum += value }
    return sum
}

test "sum" {
    let pair = Pair(i32) { left: 1, right: 2 }
    assert_equal(pair.left + pair.right, 3)
}
'''

MAIN = 'import helper.{twice}\n\nfn main() {\n    let doubled: i32 = twice(21)\n    print(doubled)\n}\n'
HELPER = 'pub fn twice(n: i32) -> i32 { return 2 * n }\n'


def _operations(data):
    return [operation.name for operation, _, _ in pickletools.genops(data)]


def _same_frozen(test, left, right):
    """Two trees have one inherited frozen form: equal records, layout and sharing."""
    from crank_lang.incremental.incremental_functions import _FrozenTree
    a, b = _FrozenTree.freeze(left), _FrozenTree.freeze(right)
    test.assertEqual(a.data, b.data)
    test.assertEqual(len(a.shared), len(b.shared))
    test.assertTrue(all(x is y for x, y in zip(a.shared, b.shared)))


class PositionalParseRecordTests(unittest.TestCase):
    def test_parsed_trees_load_as_the_inherited_form_loads_them_from_fewer_bytes(self):
        from crank_lang.frontend.modules import _parse_module
        from crank_lang.incremental.incremental_functions import _FrozenTree, _ProgramParseCache
        sources = [('m.crk', SOURCE)] + [(str(path), path.read_text()) for path in (
            ROOT / 'core/text.crk', ROOT / 'core/sort.crk', ROOT / 'base/task.crk')]
        for lossless in ({}, {'_identity_sink': lambda program, tokens: None}):
            for path, text in sources:
                with self.subTest(path=path, lossless=bool(lossless)):
                    tree = _parse_module(path, text, **lossless)
                    compact, inherited = _ProgramParseCache._freeze(tree), _FrozenTree.freeze(tree)
                    self.assertIs(type(compact), _FrozenTree)
                    self.assertIs(type(compact.data), bytes)
                    # No record is written as a class plus a named state.
                    operations = _operations(compact.data)
                    self.assertNotIn('NEWOBJ', operations)
                    self.assertNotIn('BUILD', operations)
                    self.assertLess(len(compact.data), len(inherited.data))
                    self.assertLess(len(operations), len(_operations(inherited.data)))
                    self.assertEqual(len(compact.shared), len(inherited.shared))
                    self.assertTrue(all(a is b for a, b in zip(compact.shared, inherited.shared)))
                    loaded = copy.deepcopy(compact)
                    self.assertEqual(loaded, tree)
                    self.assertEqual(loaded.dump(), tree.dump())
                    _same_frozen(self, loaded, copy.deepcopy(tree))
                    _same_frozen(self, loaded, copy.deepcopy(inherited))
                    # The bytes are those of the tree's private copy and of a second write.
                    self.assertEqual(_ProgramParseCache._freeze(copy.deepcopy(tree)).data, compact.data)
                    self.assertEqual(_ProgramParseCache._freeze(loaded).data, compact.data)

    def test_sharing_and_immutable_identities_are_kept(self):
        from crank_lang.frontend.frontend import Node, StaticTable, Token, Ty
        from crank_lang.incremental.incremental_functions import _ProgramParseCache
        from crank_lang.semantics.affine import Affine
        ty, length = Ty('array', Ty('i32'), 4), Affine(2, (('n', 1),))
        table = StaticTable('t', Ty('i32'), (1, 2))
        token = Token('name', 'x', 0, 1, 1, 1, 'm.crk')
        leaf = Node('name', token, 'x', [], {'type': ty, 'length': length, 'table': table})
        tree = Node('block', token, None, [leaf, leaf], {'again': [leaf], 'types': (ty, ty)})
        thawed, expected = copy.deepcopy(_ProgramParseCache._freeze(tree)), copy.deepcopy(tree)
        self.assertEqual(thawed, expected)
        self.assertIsNot(thawed, tree)
        self.assertIsNot(thawed.children[0], leaf)
        self.assertIsNot(thawed.token, token)
        self.assertIs(thawed.children[0], thawed.children[1])
        self.assertIs(thawed.children[0], thawed.attrs['again'][0])
        self.assertIs(thawed.token, thawed.children[0].token)
        for name, value in (('type', ty), ('length', length), ('table', table)):
            self.assertIs(thawed.children[0].attrs[name], value)
        _same_frozen(self, thawed, expected)

    def test_other_attribute_layouts_and_subclasses_keep_their_named_state(self):
        from crank_lang.frontend.frontend import Node, Token
        from crank_lang.incremental.incremental_functions import _ProgramParseCache

        extra = Token('name', 'x', 0, 1, 1, 1, 'm.crk')
        extra.note = ['kept']
        reordered = Token('name', 'y', 2, 3, 1, 3, 'm.crk')
        del reordered.kind
        reordered.kind = 'name'
        missing = Token('name', 'z', 4, 5, 1, 5, 'm.crk')
        del missing.file
        marked = Node('name', extra, 'x')
        marked.resolved = reordered
        tree = Node('block', missing, None, [marked, Node('name', reordered, 'y'), _Derived('name', missing, 'z')])
        frozen = _ProgramParseCache._freeze(tree)
        self.assertIsNotNone(frozen)
        thawed = copy.deepcopy(frozen)
        first, second, third = thawed.children
        self.assertEqual(vars(first.token), vars(extra))
        self.assertEqual(first.token.note, ['kept'])
        self.assertIsNot(first.token.note, extra.note)
        self.assertEqual(list(vars(first.resolved)), list(vars(reordered)))
        self.assertEqual(list(vars(first)), ['kind', 'token', 'value', 'children', 'attrs', 'resolved'])
        self.assertIs(first.resolved, second.token)
        self.assertNotIn('file', vars(thawed.token))
        self.assertIs(thawed.token, third.token)
        self.assertIs(type(third), _Derived)
        self.assertEqual(third.built, 1)  # Loaded from its state, not constructed again.
        self.assertEqual(vars(third), vars(tree.children[2]) | {'token': third.token})
        # Exactly the plain records are positional.
        self.assertEqual(_operations(frozen.data).count('NEWOBJ'), 5)

    def test_cycles_load_as_the_inherited_form_loads_them(self):
        from crank_lang.frontend.frontend import Node, Token
        from crank_lang.incremental.incremental_functions import _FrozenTree, _ProgramParseCache
        token = Token('name', 'x', 0, 1, 1, 1, 'm.crk')
        # A cycle that passes through a list or dict is written positionally and closes on one record.
        tree = Node('block', token, None, [Node('name', token, 'x'), Node('name', token, 'y')])
        tree.children[0].attrs['parent'] = tree
        tree.children[1].attrs['parents'] = [tree, tree.children[0]]
        tree.attrs['first'] = tree.children[0]
        frozen = _ProgramParseCache._freeze(tree)
        self.assertNotIn('NEWOBJ', _operations(frozen.data))
        loaded = copy.deepcopy(frozen)
        self.assertIsNot(loaded, tree)
        self.assertIs(loaded.children[0].attrs['parent'], loaded)
        self.assertEqual([id(node) for node in loaded.children[1].attrs['parents']],
                         [id(loaded), id(loaded.children[0])])
        self.assertIs(loaded.attrs['first'], loaded.children[0])
        self.assertIs(loaded.children[1].token, loaded.token)
        _same_frozen(self, loaded, copy.deepcopy(tree))
        # A Node reached again through its own fields alone has no positional form.
        for value in (lambda node: node, lambda node: (node, 1)):
            with self.subTest(value=type(value(None)).__name__):
                tree = Node('block', token, None, [Node('name', token, 'x')])
                tree.value = value(tree)
                self.assertIsNone(_ProgramParseCache._freeze(tree))
                cache = _ProgramParseCache()
                held = cache._retain(('m.crk', b''), tree)
                self.assertIs(type(held), _FrozenTree)
                self.assertEqual(held.data, _FrozenTree.freeze(tree).data)
                loaded = cache._restore(('m.crk', b''), held)
                self.assertIsNot(loaded, tree)
                self.assertIs(loaded.value if type(loaded.value) is Node else loaded.value[0], loaded)
                self.assertIs(loaded.children[0].token, loaded.token)

    def test_only_exactly_rebuildable_dataclasses_are_positional(self):
        from dataclasses import dataclass, field
        from crank_lang.frontend.frontend import Node, Token
        from crank_lang.incremental.incremental_functions import _ProgramParseCache

        @dataclass
        class Checked:
            name: str

            def __post_init__(self):
                self.name = self.name.upper()

        @dataclass
        class Derived:
            name: str
            size: int = field(init=False, default=0)

        @dataclass(slots=True)
        class Slotted:
            name: str
        self.assertEqual(_ProgramParseCache._positional(Token),
                         ('kind', 'text', 'start', 'end', 'line', 'col', 'file'))
        self.assertEqual(_ProgramParseCache._positional(Node), ('kind', 'token', 'value', 'children', 'attrs'))
        for record in (Checked, Derived, Slotted):
            self.assertIsNone(_ProgramParseCache._positional(record), record.__name__)


def _derived():
    from dataclasses import dataclass
    from crank_lang.frontend.frontend import Node

    @dataclass(eq=False)
    class _Derived(Node):
        built = 0

        def __post_init__(self):
            self.built += 1
    _Derived.__qualname__ = '_Derived'
    return _Derived


_Derived = _derived()


class CacheIsolationTests(unittest.TestCase):
    def test_hits_are_private_and_a_changed_text_replaces_its_revision(self):
        from crank_lang.frontend.modules import _parse_module
        from crank_lang.incremental.incremental_functions import _FrozenTree, _ProgramParseCache

        def fresh(text):
            return _parse_module('m.crk', text, _identity_sink=lambda program, tokens: None)
        edited = SOURCE.replace('left: 1', 'left: 5')
        cache = _ProgramParseCache(collect_identities=True)
        cache.begin_request()
        missed, identity = cache.parse_with_identity('m.crk', SOURCE)
        held, = cache._entries.values()
        self.assertEqual(held.data, _ProgramParseCache._freeze(fresh(SOURCE)).data)
        # The request that parsed the tree rewrites it: the bytes were written first.
        missed.children[0].token.text = 'changed'
        missed.children[0].attrs['changed'] = True
        missed.children.reverse()
        cache.begin_request()
        first, first_identity = cache.parse_with_identity('m.crk', SOURCE)
        self.assertEqual(first, fresh(SOURCE))
        self.assertIs(first_identity, identity)
        # A later request rewrites its own tree, tokens included.
        for node in first.children:
            node.token.line = -1
            node.token.file = 'elsewhere.crk'
            node.children.clear()
            node.attrs['seen'] = first
        cache.begin_request()
        second = cache.parse('m.crk', SOURCE)
        self.assertEqual(second, fresh(SOURCE))
        self.assertEqual(second.dump(), fresh(SOURCE).dump())
        self.assertTrue(all(a is not b and a.token is not b.token for a, b in zip(first.children, second.children)))
        self.assertEqual((cache.hits, cache.misses), (2, 1))
        self.assertIs(cache._entries[cache._by_path['m.crk']], held)
        # An edit is a miss that replaces the revision; the old bytes are released.
        cache.begin_request()
        changed, changed_identity = cache.parse_with_identity('m.crk', edited)
        self.assertEqual((cache.hits, cache.misses, len(cache._entries)), (2, 2, 1))
        self.assertEqual(changed, fresh(edited))
        self.assertNotEqual(changed, second)
        self.assertIsNot(changed_identity, identity)
        self.assertIsNot(cache._entries[cache._by_path['m.crk']], held)
        self.assertEqual(copy.deepcopy(held), fresh(SOURCE))  # The replaced bytes were never rewritten.
        # Going back is a miss again and gives the first text's tree, not the edit's.
        cache.begin_request()
        back, back_identity = cache.parse_with_identity('m.crk', SOURCE)
        self.assertEqual((cache.hits, cache.misses, len(cache._entries)), (2, 3, 1))
        self.assertEqual(back, fresh(SOURCE))
        self.assertEqual(back_identity, identity)
        self.assertIs(type(cache._entries[cache._by_path['m.crk']]), _FrozenTree)

    def test_diagnostics_in_reused_trees_are_those_of_a_load_without_the_cache(self):
        from crank_lang.frontend.frontend import Fault
        from crank_lang.frontend.modules import ModuleLoader, ParseCache
        from crank_lang.incremental.incremental_functions import _ProgramParseCache

        def outcome(path, parse_cache):
            loader = ModuleLoader(parse_cache=parse_cache, stable_identities=True)
            try:
                diagnostics = loader.load(path)[2]
            except Fault as fault:
                diagnostics = [fault.diagnostic]
            return [(found.issue(), found.token.file, found.token.kind, found.token.text) for found in diagnostics]

        with tempfile.TemporaryDirectory() as tmp:
            main, helper = Path(tmp).resolve() / 'main.crk', Path(tmp).resolve() / 'helper.crk'
            cache = _ProgramParseCache(collect_identities=True)
            steps = (
                ('clean', MAIN, HELPER, (0, 2), False),
                ('unchanged', MAIN, HELPER, (2, 0), False),
                # The fault is in main.crk, whose tree is a hit.
                ('arity', MAIN, HELPER.replace('n: i32)', 'n: i32, m: i32)').replace('2 * n', 'm * n'), (1, 1), True),
                ('type', MAIN, HELPER.replace('-> i32', '-> bool').replace('2 * n', 'n > 2'), (1, 1), True),
                ('syntax', MAIN.replace('twice(21)', 'twice(21'), HELPER, None, True),
                # The text that failed to parse replaced nothing: main.crk is still its last parsed text.
                ('reverted', MAIN, HELPER, (1, 1), False),
                ('unchanged again', MAIN, HELPER, (2, 0), False),
            )
            for name, main_text, helper_text, counts, fails in steps:
                with self.subTest(step=name):
                    main.write_text(main_text)
                    helper.write_text(helper_text)
                    hits, misses = cache.hits, cache.misses
                    cache.begin_request()
                    found = outcome(main, cache)
                    expected = outcome(main, ParseCache(collect_identities=True))
                    self.assertEqual(found, expected)
                    self.assertEqual(bool(found), fails)
                    if fails:
                        self.assertEqual(found[0][1], str(main))
                    if counts is not None:
                        self.assertEqual((cache.hits - hits, cache.misses - misses), counts)
                    self.assertEqual(set(cache._by_path.values()), set(cache._entries))
                    self.assertLessEqual(len(cache._entries), 2)


if __name__ == '__main__':
    unittest.main()
