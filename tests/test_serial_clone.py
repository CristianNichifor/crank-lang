"""clone_ast copies a node's token, lists and dicts in the node's own frame.

The in-frame copies must register what the separate branches register: one
copy for each alias, no storage shared with the source, and the general
copier for anything that is not a plain lexer token, list or dict.
"""
import copy
import sys
import unittest

from crank_lang.frontend import frontend
from crank_lang.frontend.frontend import Node, Token, Ty, clone_ast
from crank_lang.semantics import affine

SHARED = (str, int, bool, float, bytes, type(None), Ty, affine.Affine)


def token(text='value', line=1):
    return Token('id', text, 0, len(text), line, 1, 'source.crk')


def shape(value, seen=None):
    """A graph as nested tuples, with each repeated object named by its first visit."""
    seen = {} if seen is None else seen
    if type(value) in SHARED:
        return value
    if id(value) in seen:
        return ('alias', seen[id(value)])
    seen[id(value)] = len(seen)
    if isinstance(value, (Node, Token)):
        return (type(value).__name__, shape(vars(value), seen))
    if type(value) is dict:
        return ('dict', [(shape(k, seen), shape(v, seen)) for k, v in value.items()])
    if type(value) in (list, tuple):
        return (type(value).__name__, [shape(item, seen) for item in value])
    if type(value) in (set, frozenset):
        return (type(value).__name__, sorted(value))
    raise AssertionError(f'unexpected value {type(value).__name__}')


def mutable_parts(value, seen=None):
    """The ids of every object a copy has to own."""
    seen = {} if seen is None else seen
    if type(value) in SHARED or id(value) in seen:
        return seen
    if type(value) is tuple:
        for item in value:
            mutable_parts(item, seen)
        return seen
    seen[id(value)] = value
    if isinstance(value, (Node, Token)):
        mutable_parts(vars(value), seen)
    elif type(value) is dict:
        for k, v in value.items():
            mutable_parts(k, seen)
            mutable_parts(v, seen)
    elif type(value) is list:
        for item in value:
            mutable_parts(item, seen)
    return seen


class SerialCloneCase(unittest.TestCase):
    def assert_clone(self, root):
        """clone_ast and both deepcopy entries agree, and none shares storage with the source."""
        expected = shape(root)
        memo = {}
        for cloned in (clone_ast(root), copy.deepcopy(root), copy.deepcopy(root, memo)):
            self.assertEqual(shape(cloned), expected)
            self.assertFalse(mutable_parts(root).keys() & mutable_parts(cloned).keys())
        self.assertEqual(shape(root), expected)
        return clone_ast(root)


class AliasIdentityTests(SerialCloneCase):
    def test_one_token_shared_by_nodes_attrs_and_values_stays_one_token(self):
        shared = token()
        leaf = Node('name', shared, 'value', attrs={'at': shared})
        root = Node('call', shared, shared, [leaf, Node('name', token('other'), 'other')],
                    {'sites': [shared, shared], 'first': leaf})
        cloned = self.assert_clone(root)
        self.assertIs(cloned.value, cloned.token)
        self.assertIs(cloned.children[0].token, cloned.token)
        self.assertIs(cloned.children[0].attrs['at'], cloned.token)
        self.assertIs(cloned.attrs['sites'][0], cloned.token)
        self.assertIs(cloned.attrs['sites'][1], cloned.token)
        self.assertIs(cloned.attrs['first'], cloned.children[0])
        self.assertIsNot(cloned.children[1].token, cloned.token)
        self.assertIs(vars(cloned.token), cloned.token.__dict__)

    def test_child_lists_and_attr_dicts_shared_between_nodes_stay_shared(self):
        children = [Node('name', token('a'), 'a')]
        attrs = {'resolved': Ty('i32'), 'params': children}
        left = Node('block', token('left'), None, children, attrs)
        right = Node('block', token('right'), None, children, attrs)
        root = Node('root', token('root'), children, [left, right], {'attrs': attrs, 'left': left})
        cloned = self.assert_clone(root)
        first, second = cloned.children
        self.assertIs(first.children, second.children)
        self.assertIs(first.attrs, second.attrs)
        self.assertIs(cloned.value, first.children)
        self.assertIs(cloned.attrs['attrs'], first.attrs)
        self.assertIs(first.attrs['params'], first.children)
        self.assertIs(cloned.attrs['left'], first)

    def test_an_alias_met_before_its_node_field_is_reused_by_the_field(self):
        # value precedes children and attrs in a node, so each is first copied by the general branches.
        shared = token()
        children, attrs = [Node('leaf', shared)], {'n': 1}
        inner = Node('inner', shared, None, children, attrs)
        root = Node('root', token('root'), [children, attrs, shared, inner], [inner])
        cloned = self.assert_clone(root)
        self.assertIs(cloned.value[0], cloned.children[0].children)
        self.assertIs(cloned.value[1], cloned.children[0].attrs)
        self.assertIs(cloned.value[2], cloned.children[0].token)
        self.assertIs(cloned.value[3], cloned.children[0])

    def test_cycles_through_children_attrs_and_state_close_on_the_copy(self):
        root = Node('root', token(), children=[Node('leaf', token('leaf'))])
        root.children.append(root)
        root.children[0].attrs['parent'] = root
        root.attrs['children'] = root.children
        root.attrs['attrs'] = root.attrs
        root.attrs['state'] = root.__dict__
        root.token.owner = root
        cloned = self.assert_clone(root)
        self.assertIs(cloned.children[1], cloned)
        self.assertIs(cloned.children[0].attrs['parent'], cloned)
        self.assertIs(cloned.attrs['children'], cloned.children)
        self.assertIs(cloned.attrs['attrs'], cloned.attrs)
        self.assertIs(cloned.attrs['state'], cloned.__dict__)
        self.assertIs(cloned.token.owner, cloned)

    def test_a_token_whose_state_is_aliased_keeps_that_alias(self):
        shared = token()
        root = Node('root', shared, shared.__dict__, attrs={'state': shared.__dict__})
        cloned = self.assert_clone(root)
        self.assertIs(cloned.value, cloned.token.__dict__)
        self.assertIs(cloned.attrs['state'], cloned.token.__dict__)

    def test_types_and_affine_lengths_are_shared_with_the_source(self):
        length, ty = affine.Affine(3), Ty('i32')
        root = Node('name', token(), 'x', attrs={'resolved': ty, 'size': length, 'again': ty})
        cloned = self.assert_clone(root)
        self.assertIs(cloned.attrs['resolved'], ty)
        self.assertIs(cloned.attrs['again'], ty)
        self.assertIs(cloned.attrs['size'], length)

    def test_a_memo_entry_supplied_by_the_caller_is_honoured_as_deepcopy_does(self):
        ty, replacement = Ty('i32'), Ty('i64')
        shared, stand_in = token(), token('stand-in')
        children, other = [Node('leaf', shared)], []
        root = Node('root', shared, None, children, {'resolved': ty})
        memo = {id(ty): replacement, id(shared): stand_in, id(children): other}
        cloned = copy.deepcopy(root, memo)
        self.assertIs(cloned.attrs['resolved'], replacement)
        self.assertIs(cloned.token, stand_in)
        self.assertIs(cloned.children, other)
        self.assertIs(memo[id(root)], cloned)
        self.assertIs(memo[id(root.__dict__)], cloned.__dict__)
        self.assertIs(memo[id(root.attrs)], cloned.attrs)


class IsolationTests(SerialCloneCase):
    def tree(self):
        leaf = Node('name', token('leaf', 2), 'leaf', attrs={'resolved': Ty('i32'), 'flags': ['a']})
        return Node('fn', token('f'), 'f', [leaf, Node('int', token('1', 3), 1)],
                    {'params': [Node('param', token('p'), 'p')], 'effects': {'io': [1]}, 'pub': True})

    def test_writes_to_the_copy_do_not_reach_the_source(self):
        root = self.tree()
        before = shape(root)
        cloned = self.assert_clone(root)
        cloned.kind, cloned.value = 'changed', 'g'
        cloned.token.file, cloned.token.line = 'other.crk', 99
        cloned.children.append(Node('extra', cloned.token))
        cloned.children[0].token.text = 'renamed'
        cloned.children[0].attrs['flags'].append('b')
        cloned.children[0].attrs['resolved'] = Ty('u8')
        cloned.attrs['params'][0].value = 'q'
        cloned.attrs['effects']['io'].append(2)
        cloned.attrs['new'] = 1
        cloned.extra = 'field'
        self.assertEqual(shape(root), before)

    def test_writes_to_the_source_do_not_reach_the_copy(self):
        root = self.tree()
        cloned = self.assert_clone(root)
        before = shape(cloned)
        root.token.line = 77
        root.children.pop()
        root.children[0].attrs['flags'].clear()
        root.attrs['effects']['io'] = None
        root.attrs['params'][0].token.text = 'renamed'
        del root.attrs['pub']
        self.assertEqual(shape(cloned), before)

    def test_two_copies_of_one_source_are_independent(self):
        root = self.tree()
        first, second = clone_ast(root), clone_ast(root)
        self.assertFalse(mutable_parts(first).keys() & mutable_parts(second).keys())
        first.children[0].attrs['flags'].append('only-first')
        first.token.col = 40
        self.assertEqual(shape(second), shape(root))

    def test_empty_children_and_attrs_of_each_node_are_separate_objects(self):
        root = Node('root', token(), children=[Node('a', token('a')), Node('b', token('b'))])
        cloned = self.assert_clone(root)
        a, b = cloned.children
        self.assertIsNot(a.children, b.children)
        self.assertIsNot(a.attrs, b.attrs)
        a.children.append(1)
        a.attrs['x'] = 1
        self.assertEqual((b.children, b.attrs), ([], {}))


class MutableDataTests(SerialCloneCase):
    def test_tokens_that_are_not_plain_lexer_tokens_use_the_general_copier(self):
        class Marked(Token):
            pass

        extra = token()
        extra.notes = ['mutable']                                   # an eighth field
        boxed = token()
        boxed.text = ['not', 'a', 'string']                         # a mutable field value
        flagged = token()
        flagged.line = True                                         # bool is not the lexer's int
        reordered = token()
        del reordered.kind
        reordered.kind = 'id'                                       # seven fields, another order
        renamed = token()
        del renamed.file
        renamed.path = 'source.crk'                                 # seven fields, another name
        keyed = token()
        del keyed.__dict__['file']
        keyed.__dict__[7] = 'source.crk'                            # a key that is not a string
        short = token()
        del short.file
        marked = Marked('id', 'value', 0, 5, 1, 1, 'source.crk')
        for held in (extra, boxed, flagged, reordered, renamed, keyed, short, marked):
            with self.subTest(fields=list(vars(held))):
                root = Node('root', held, children=[Node('leaf', held)], attrs={'at': held})
                cloned = self.assert_clone(root)
                self.assertIs(type(cloned.token), type(held))
                self.assertEqual(list(vars(cloned.token)), list(vars(held)))
                self.assertIs(cloned.children[0].token, cloned.token)
                self.assertIs(cloned.attrs['at'], cloned.token)
        self.assertIsNot(self.assert_clone(Node('root', extra)).token.notes, extra.notes)
        self.assertIsNot(self.assert_clone(Node('root', boxed)).token.text, boxed.text)

    def test_a_lexer_token_copy_has_the_fields_of_its_source_and_its_own_state(self):
        source = token('name', 12)
        cloned = self.assert_clone(Node('root', source)).token
        self.assertIs(type(cloned), Token)
        self.assertEqual(cloned, source)
        self.assertEqual(list(vars(cloned)), list(frontend._TOKEN_FIELDS))
        for name in frontend._TOKEN_FIELDS:
            self.assertIs(getattr(cloned, name), getattr(source, name))

    def test_node_fields_holding_other_data_are_copied_like_deepcopy(self):
        class Extended(Node):
            pass

        shared = token()
        inner = Node('leaf', shared)
        cases = {
            'children is a tuple': Node('root', shared, children=(inner, inner)),
            'children is None': Node('root', shared, children=None, attrs=None),
            'attrs holds containers': Node('root', shared, attrs={
                'list': [[1, [2]], {'k': [inner]}], 'tuple': (inner, [3]), 'plain': (1, 'x'),
                'set': {1, 2}, 'float': 1.5, 'bytes': b'raw', 3: 'int key', (1, 2): 'tuple key'}),
            'value is a node': Node('root', shared, inner, [inner]),
            'token is a node': Node('root', inner, children=[inner]),
            'token is None': Node('root', None, children=[inner]),
            'subclass child': Node('root', shared, children=[Extended('extended', shared, children=[inner]), inner]),
        }
        for name, root in cases.items():
            with self.subTest(case=name):
                self.assert_clone(root)
        root = cases['attrs holds containers']
        cloned = clone_ast(root)
        self.assertIs(cloned.attrs['plain'], root.attrs['plain'])
        self.assertIsNot(cloned.attrs['tuple'], root.attrs['tuple'])
        self.assertIsNot(cloned.attrs['set'], root.attrs['set'])
        self.assertIs(cloned.attrs['tuple'][0], cloned.attrs['list'][1]['k'][0])
        subclass = clone_ast(cases['subclass child'])
        self.assertIs(type(subclass.children[0]), Extended)
        self.assertIs(subclass.children[0].children[0], subclass.children[1])

    def test_extra_and_missing_node_fields_survive(self):
        root = Node('root', token(), children=[Node('leaf', token('leaf'))])
        root.extension = {'children': root.children, 'notes': [root.token]}
        root.children[0].scratch = [root.children[0]]
        del root.children[0].value
        cloned = self.assert_clone(root)
        self.assertIs(cloned.extension['children'], cloned.children)
        self.assertIs(cloned.extension['notes'][0], cloned.token)
        self.assertIs(cloned.children[0].scratch[0], cloned.children[0])
        self.assertNotIn('value', vars(cloned.children[0]))

    def test_dict_roots_and_the_record_copier_agree_with_clone_ast(self):
        shared = token()
        record = Node('record', shared, 'R', [Node('field', shared, 'x', attrs={'type': Ty('i32')})])
        table = {'R': record, 'alias': record, 'fields': record.children}
        cloned = self.assert_clone(table)
        self.assertIs(cloned['alias'], cloned['R'])
        self.assertIs(cloned['fields'], cloned['R'].children)
        memo = {}
        direct = frontend._copy_ast_record(record, memo)
        self.assertEqual(shape(direct), shape(record))
        self.assertIs(memo[id(record)], direct)
        self.assertIs(memo[id(record.__dict__)], direct.__dict__)
        self.assertIs(memo[id(shared)], direct.token)
        again = frontend._copy_ast_record(record, memo)  # a second request still makes a record
        self.assertIsNot(again, direct)
        self.assertIs(again.__dict__, direct.__dict__)
        self.assertIs(memo[id(record)], again)


def _stack_depth():
    depth, frame = 0, sys._getframe()
    while frame is not None:
        depth, frame = depth + 1, frame.f_back
    return depth


class FrameTests(unittest.TestCase):
    LEVELS = 300

    def with_budget(self, frames, action):
        previous = sys.getrecursionlimit()
        sys.setrecursionlimit(_stack_depth() + frames)
        try:
            return action()
        finally:
            sys.setrecursionlimit(previous)

    def test_copy_depth_matches_the_selected_copier(self):
        shared = token()
        root = Node('leaf', shared)
        for level in range(self.LEVELS):
            root = Node('binary', token('+', level), '+', [root, Node('leaf', shared)],
                        {'resolved': Ty('i32'), 'operands': [level]})
        for entry in (clone_ast, copy.deepcopy):
            with self.subTest(entry=entry.__name__):
                # Python versions that honor atomic memo overrides must use
                # deepcopy's dict/list recursion. Only the inlined copier
                # promises one frame per node level.
                frames = self.LEVELS if frontend._COPY_ATOMICS_IGNORE_MEMO else 10 * self.LEVELS
                cloned = self.with_budget(frames + 40, lambda: entry(root))
                depth = 0
                while cloned.children:
                    self.assertEqual(cloned.token.line, self.LEVELS - 1 - depth)
                    self.assertEqual(cloned.attrs['operands'], [self.LEVELS - 1 - depth])
                    cloned, depth = cloned.children[0], depth + 1
                self.assertEqual(depth, self.LEVELS)
                with self.assertRaises(RecursionError):
                    self.with_budget(self.LEVELS // 2, lambda: entry(root))


if __name__ == '__main__':
    unittest.main()
