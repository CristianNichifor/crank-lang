"""clone_ast must reproduce copy.deepcopy for compiler AST graphs exactly."""
import copy
from pathlib import Path
import unittest
from unittest.mock import patch

import affine
import frontend
import generic_data
import ir
from frontend import Node, Token, Ty, clone_ast

ROOT = Path(__file__).resolve().parents[1]
CORPUS = ('examples/generic-data.uni', 'selfhost/parser-driver.uni',
          'examples/compiler-workload/main.uni', 'core/map.uni', 'core/key_set.uni')


def assert_same_graph(test, left, right, source):
    """Walk two graphs in step: equal shape, shared leaves, one-to-one identities."""
    forward, backward = {}, {}
    pending = [(left, right, source)]
    while pending:
        a, b, s = pending.pop()
        test.assertIs(type(a), type(b))
        if type(a) in frontend._CLONE_SHARED:
            test.assertIs(a, b)
            test.assertIs(a, s)
            continue
        test.assertIsNot(a, s)
        test.assertIsNot(b, s)
        if id(a) in forward:
            test.assertIs(forward[id(a)], b)
            continue
        test.assertNotIn(id(b), backward)
        forward[id(a)], backward[id(b)] = b, a
        if isinstance(a, (Node, Token)):
            pending.append((vars(a), vars(b), vars(s)))
        elif type(a) is list:
            test.assertEqual(len(a), len(b))
            pending.extend(zip(a, b, s))
        elif type(a) is dict:
            test.assertEqual(list(a), list(b))
            pending.extend((a[k], b[k], s[k]) for k in a)
        else:
            test.fail(f'unexpected AST value {type(a).__name__}')


class CloneAstTests(unittest.TestCase):
    def corpus_roots(self, path):
        roots = []

        def record(value):
            roots.append(value)
            return clone_ast(value)

        from modules import compile_path
        with patch.object(ir, 'clone_ast', record), patch.object(generic_data, 'clone_ast', record):
            _, checker, diagnostics, _ = compile_path(ROOT / path)
            self.assertEqual(diagnostics, [])
            ir.lower(checker)
        return roots

    def test_corpus_generic_copies_match_deepcopy(self):
        for path in CORPUS:
            with self.subTest(path=path):
                roots = self.corpus_roots(path)
                self.assertTrue(roots)
                for root in roots:
                    assert_same_graph(self, clone_ast(root), copy.deepcopy(root), root)

    def test_corpus_ir_and_c_match_deepcopy(self):
        from backend import CBackend
        from benchmark_semantic_session import canonical_ir_sha256
        from modules import compile_path
        for path in CORPUS:
            with self.subTest(path=path):
                outputs = []
                for reference in (False, True):
                    clone = copy.deepcopy if reference else clone_ast
                    with patch.object(ir, 'clone_ast', clone), \
                            patch.object(generic_data, 'clone_ast', clone):
                        _, checker, diagnostics, _ = compile_path(ROOT / path)
                        self.assertEqual(diagnostics, [])
                        lowered = ir.lower(checker)
                        backend = CBackend(lowered)
                        generated, manifest = backend.generate()
                        outputs.append((canonical_ir_sha256(lowered), generated, manifest,
                                        backend.native_header,
                                        tuple(backend.native_modules.items()),
                                        backend.native_entry))
                self.assertEqual(outputs[0], outputs[1])

    def test_aliases_cycles_state_and_extensions_match_deepcopy(self):
        token = Token('id', 'value', 0, 5, 1, 1, 'source.uni')
        length = affine.Affine(3)
        child = Node('name', token, 'value', attrs={'resolved': Ty('i32'), 'size': length})
        node = Node('root', token, children=[child, child], attrs={'same': child})
        node.attrs['self'] = node
        node.attrs['list'] = node.children
        node.extension = {'children': node.children}
        node.state_alias = node.__dict__
        cloned = clone_ast(node)
        assert_same_graph(self, cloned, copy.deepcopy(node), node)
        self.assertIs(cloned.children[0], cloned.attrs['same'])
        self.assertIs(cloned.attrs['self'], cloned)
        self.assertIs(cloned.attrs['list'], cloned.children)
        self.assertIs(cloned.extension['children'], cloned.children)
        self.assertIs(cloned.state_alias, cloned.__dict__)
        self.assertIs(cloned.token, cloned.children[0].token)
        self.assertIs(cloned.children[0].attrs['size'], length)
        cloned.token.file = 'other.uni'
        cloned.children.append(Node('extra', cloned.token))
        self.assertEqual(token.file, 'source.uni')
        self.assertEqual(len(node.children), 2)

    def test_unknown_values_and_subclasses_use_deepcopy_with_shared_memo(self):
        class Extended(Node):
            pass

        token = Token('id', 'value', 0, 5, 1, 1, 'source.uni')
        token.meta = ['mutable']
        inner = Node('leaf', token)
        extended = Extended('extended', token, children=[inner])
        node = Node('root', token, value=(inner, 'x'), children=[extended],
                    attrs={'set': {1, 2}, 'pair': (1, 'y')})
        cloned = clone_ast(node)
        reference = copy.deepcopy(node)
        self.assertIs(type(cloned.children[0]), Extended)
        self.assertIs(cloned.value[0], cloned.children[0].children[0])
        self.assertIs(cloned.children[0].token, cloned.token)
        self.assertIsNot(cloned.token.meta, token.meta)
        self.assertEqual(cloned.token.meta, ['mutable'])
        self.assertIs(cloned.attrs['pair'], node.attrs['pair'])
        self.assertIsNot(cloned.attrs['set'], node.attrs['set'])
        self.assertEqual(cloned.dump(), reference.dump())


if __name__ == '__main__':
    unittest.main()
