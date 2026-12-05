"""AST specialization copies preserve identity relationships without sharing mutation."""
import copy
import unittest
from unittest.mock import patch

from frontend import Node, Token, Ty, compile_source


class AstCopyTests(unittest.TestCase):
    def test_graph_aliases_cycles_extensions_and_locations_remain_independent(self):
        token = Token('id', 'value', 0, 5, 1, 1, 'source.uni')
        child = Node('name', token, 'value', attrs={'resolved': Ty('i32')})
        node = Node('root', token, children=[child, child], attrs={'same': child})
        node.attrs['self'] = node
        node.extension = {'children': node.children}
        node.state_alias = node.__dict__
        cloned = copy.deepcopy(node)
        self.assertIs(cloned.children[0], cloned.children[1])
        self.assertIs(cloned.children[0], cloned.attrs['same'])
        self.assertIs(cloned.attrs['self'], cloned)
        self.assertIs(cloned.extension['children'], cloned.children)
        self.assertIs(cloned.state_alias, cloned.__dict__)
        self.assertIs(cloned.token, cloned.children[0].token)
        self.assertIsNot(cloned.token, token)
        cloned.token.file = 'other.uni'
        cloned.children[0].attrs['resolved'] = Ty('u64')
        cloned.children.append(Node('extra', cloned.token))
        self.assertEqual(token.file, 'source.uni')
        self.assertEqual(child.attrs['resolved'], Ty('i32'))
        self.assertEqual(len(node.children), 2)

    def test_generic_program_matches_standard_copy_and_preserves_input_graph(self):
        source = '''type Box(comptime T:Type){value:T}
            fn unbox(comptime T:Type,b:Box(T))->T {return b.value}
            fn main()->i32 {return unbox(i32,Box(i32){value:17})}
        '''
        ast, _, checker, diagnostics = compile_source(source)
        self.assertEqual(diagnostics, [])
        original = ast.dump()
        fast = copy.deepcopy(ast)
        with patch.object(Node, '__deepcopy__', None), patch.object(Token, '__deepcopy__', None):
            reference = copy.deepcopy(ast)
            other, _, other_checker, other_diagnostics = compile_source(source)
        self.assertEqual(fast.dump(), reference.dump())
        self.assertEqual(ast.dump(), original)
        self.assertEqual(other_diagnostics, [])
        self.assertEqual(checker.program.dump(), other_checker.program.dump())


if __name__ == '__main__':
    unittest.main()
