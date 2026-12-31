"""AST specialization copies preserve identity relationships without sharing mutation."""
import copy
from contextlib import nullcontext
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend import frontend
from crank_lang.frontend.frontend import Node, Token, Ty, clone_ast, compile_source


def reference_token_copy(token, memo):
    """The original Token copy hook before scalar state-copy optimization."""
    result = object.__new__(type(token))
    memo[id(token)] = result
    result.__dict__ = copy.deepcopy(vars(token), memo)
    return result


PROGRAM = """type Shape { side: i32 }
const UNIT: Shape = Shape { side: 3 }
fn same(comptime T: Type, value: T) -> T { return value }
fn check(value: i32) -> i32 {
    if value > 7 { return 0 }
    return same(i32, value) + UNIT.side
}
fn main() -> i32 { return check(1) }
"""


def graph(value, seen=None):
    """The shape of a tree with every shared object numbered, so aliases count."""
    seen = {} if seen is None else seen
    if value is None or isinstance(value, (str, int, float, bytes, Ty)): return type(value).__name__, value
    if id(value) in seen: return "again", seen[id(value)]
    seen[id(value)] = len(seen)
    if isinstance(value, (Node, Token)): return type(value).__name__, graph(vars(value), seen)
    if isinstance(value, dict): return "dict", [(graph(k, seen), graph(v, seen)) for k, v in value.items()]
    if isinstance(value, (list, tuple)): return type(value).__name__, [graph(v, seen) for v in value]
    return type(value).__name__, repr(value)


class AstCopyTests(unittest.TestCase):
    def test_scalar_token_state_aliases_survive_both_graph_orders_and_shared_state(self):
        for state_first in (False, True):
            with self.subTest(state_first=state_first):
                token = Token('id', 'value', 0, 5, 1, 1, 'source.crk')
                other = Token('id', 'other', 8, 13, 2, 1, 'other.crk')
                other.__dict__ = token.__dict__
                state = vars(token)
                graph = [state, token, other, token] if state_first else [token, state, other, token]
                cloned = copy.deepcopy(graph)
                cloned_state, cloned_token = (cloned[0], cloned[1]) if state_first else (cloned[1], cloned[0])
                self.assertIs(vars(cloned_token), cloned_state)
                self.assertIs(vars(cloned[2]), cloned_state)
                self.assertIs(cloned[-1], cloned_token)
                self.assertIsNot(cloned_token, token)
                self.assertIsNot(cloned_state, state)
                self.assertEqual(list(cloned_state.items()), list(state.items()))
                cloned_state['file'] = 'changed.crk'
                self.assertEqual(cloned_token.file, 'changed.crk')
                self.assertEqual(cloned[2].file, 'changed.crk')
                self.assertEqual(token.file, 'source.crk')

    def test_token_copy_obeys_preseeded_object_and_state_memo(self):
        token = Token('id', 'value', 0, 5, 1, 1, 'source.crk')
        existing = Token('id', 'memo', 0, 4, 1, 1, 'memo.crk')
        self.assertIs(copy.deepcopy(token, {id(token): existing}), existing)
        replacement_state = dict(vars(token), file='state-memo.crk')
        memo = {id(vars(token)): replacement_state}
        cloned = copy.deepcopy(token, memo)
        self.assertIs(vars(cloned), replacement_state)
        self.assertIs(memo[id(token)], cloned)
        self.assertEqual(cloned.file, 'state-memo.crk')
        self.assertEqual(token.file, 'source.crk')
        memo = {}
        cloned = copy.deepcopy(token, memo)
        self.assertIs(memo[id(token)], cloned)
        self.assertIs(memo[id(vars(token))], vars(cloned))
        self.assertTrue(any(value is vars(token) for value in memo.get(id(memo), ())))

    def test_atomic_memo_overrides_match_original_hook_on_current_python(self):
        token = Token('id', 'value', 0, 5, 1, 1, 'source.crk')
        key = next(iter(vars(token)))
        for overrides in ({id(key): 'copied-key'}, {id(token.text): 'copied-value'}):
            with self.subTest(overrides=overrides):
                candidate = copy.deepcopy(token, dict(overrides))
                with patch.object(Token, '__deepcopy__', reference_token_copy):
                    reference = copy.deepcopy(token, dict(overrides))
                # Atomic memo handling differs between supported Python versions.
                self.assertEqual(list(vars(candidate).items()), list(vars(reference).items()))

    def test_atomic_memo_capability_matches_live_deepcopy_behavior(self):
        values = ('value', 12345, True, 1.25, b'value', None)
        observed = all(
            copy.deepcopy(value, {id(value): object()}) is value
            for value in values
        )
        self.assertIs(frontend._COPY_ATOMICS_IGNORE_MEMO, observed)

    def test_atomic_key_and_value_memo_overrides_match_original_for_supported_types(self):
        values = ('value', 12345, True, 1.25, b'value', None)
        for value in values:
            with self.subTest(value_type=type(value)):
                token = Token('id', value, 0, 5, 1, 1, 'source.crk')
                key = next(key for key in vars(token) if key == 'text')
                overrides = ({id(key): 'memo-key'}, {id(value): 'memo-value'})
                for override in overrides:
                    with self.subTest(override=tuple(override)):
                        candidate = copy.deepcopy(token, dict(override))
                        with patch.object(Token, '__deepcopy__', reference_token_copy):
                            reference = copy.deepcopy(token, dict(override))
                        self.assertEqual(list(vars(candidate).items()), list(vars(reference).items()))

    def test_conservative_atomic_memo_mode_preserves_compiled_ir(self):
        from tools.bench.edit_support import canonical_ir_sha256
        from crank_lang.ir.ir import lower
        source = '''type Box(comptime T:Type){value:T}
            fn unbox(comptime T:Type,b:Box(T))->T {return b.value}
            fn main()->i32 {return unbox(i32,Box(i32){value:17})}
        '''
        ast, _, checker, diagnostics = compile_source(source)
        self.assertEqual(diagnostics, [])
        normal = canonical_ir_sha256(lower(checker))
        with patch.object(frontend, '_COPY_ATOMICS_IGNORE_MEMO', False):
            conservative_ast, _, conservative_checker, conservative_diagnostics = compile_source(source)
        self.assertEqual(conservative_diagnostics, [])
        self.assertEqual(ast.dump(), conservative_ast.dump())
        self.assertEqual(normal, canonical_ir_sha256(lower(conservative_checker)))

    def test_subclass_state_access_matches_original_hook(self):
        observations = []
        class ObservedToken(Token):
            def __getattribute__(self, name):
                if name == '__dict__':
                    observations.append(name)
                return super().__getattribute__(name)
        token = ObservedToken('id', 'value', 0, 5, 1, 1, 'source.crk')
        copy.deepcopy(token)
        candidate_accesses = tuple(observations)
        observations.clear()
        with patch.object(Token, '__deepcopy__', reference_token_copy):
            copy.deepcopy(token)
        self.assertEqual(candidate_accesses, tuple(observations))

    def test_token_mutable_unknown_and_subclass_metadata_keep_standard_copy_behavior(self):
        class ExtendedToken(Token): pass
        class CopiedString(str):
            def __deepcopy__(self, memo):
                return CopiedString(str(self) + '-copied')
        class Metadata:
            def __deepcopy__(self, memo):
                result = Metadata()
                memo[id(self)] = result
                return result
        for token_type in (Token, ExtendedToken):
            with self.subTest(token_type=token_type):
                token = token_type('id', 'value', 0, 5, 1, 1, CopiedString('source.crk'))
                token.metadata = {'items': [1, 2], 'token': token}
                token.items_alias = token.metadata['items']
                token.state_alias = vars(token)
                token.unknown = Metadata()
                token.unknown_alias = token.unknown
                cloned = copy.deepcopy(token)
                with patch.object(Token, '__deepcopy__', reference_token_copy):
                    reference = copy.deepcopy(token)
                for result in (cloned, reference):
                    self.assertIs(type(result), token_type)
                    self.assertIs(result.metadata['token'], result)
                    self.assertIs(result.items_alias, result.metadata['items'])
                    self.assertIs(result.state_alias, vars(result))
                    self.assertIs(result.unknown_alias, result.unknown)
                    self.assertIsNot(result.metadata, token.metadata)
                    self.assertIsNot(result.items_alias, token.items_alias)
                    self.assertIsNot(result.unknown, token.unknown)
                    self.assertEqual(result.file, 'source.crk-copied')
                cloned.items_alias.append(3)
                self.assertEqual(token.items_alias, [1, 2])
                self.assertEqual(reference.items_alias, [1, 2])
        scalar_extension = Token('id', 'value', 0, 5, 1, 1, CopiedString('source.crk'))
        self.assertEqual(copy.deepcopy(scalar_extension).file, 'source.crk-copied')
        # A non-exact string key must retain its own deepcopy behavior as well.
        plain = Token('id', 'value', 0, 5, 1, 1, 'source.crk')
        vars(plain)[CopiedString('extension')] = 7
        copied_plain = copy.deepcopy(plain)
        self.assertIn('extension-copied', vars(copied_plain))
        self.assertNotIn('extension', vars(copied_plain))
        observations = []
        class ObservedMetaclass(type):
            def __hash__(cls):
                observations.append('hash')
                return super().__hash__()
        class UnknownValue(metaclass=ObservedMetaclass): pass
        plain = Token('id', 'value', 0, 5, 1, 1, 'source.crk')
        plain.unknown = UnknownValue()
        copy.deepcopy(plain)
        candidate_observations = tuple(observations)
        observations.clear()
        with patch.object(Token, '__deepcopy__', reference_token_copy):
            copy.deepcopy(plain)
        self.assertEqual(candidate_observations, tuple(observations))

    def test_real_generic_and_owner_ir_and_c_match_original_token_copy(self):
        from crank_lang.backends.c.backend import CBackend
        from tools.bench.edit_support import canonical_ir_sha256
        from crank_lang.ir.ir import lower
        from crank_lang.frontend.modules import compile_path
        programs = (
            '''type Box(comptime U:Type){value:U}
               fn keep(comptime T:Type,x:T)->T{return x}
               fn sum(comptime N:usize,values:[N]i32)->i32{
                   mut total=0 for value in values {total+=value} return total
               }
               fn main()->i32{
                   let box=keep(Box(i32),Box(i32){value:7})
                   return box.value+sum(2,[2]i32{1,2})
               }''',
            '''import "base:mem"

error Error { include mem.Error }

type Pair {second:i32,first:i32}
               fn inspect(data:ref Buffer(u8))->usize{return data.len}
               fn work()->Error!usize{
                   mut heap = system_allocator()
                   let data=try buffer(u8,mut heap,2)
                   let pair=Pair{second:2,first:1}
                   assert_equal(pair.first,1)
                   return inspect(ref data)
               }
               fn main()->i32{return (work() catch 0) as i32}''',
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'main.crk'
            for source in programs:
                with self.subTest(source=source):
                    path.write_text(source)
                    outputs = []
                    for reference in (False, True):
                        context = patch.object(Token, '__deepcopy__', reference_token_copy) if reference else nullcontext()
                        with context:
                            _, checker, diagnostics, _ = compile_path(path)
                            self.assertEqual(diagnostics, [])
                            ir = lower(checker)
                            backend = CBackend(ir)
                            generated, manifest = backend.generate()
                            outputs.append((canonical_ir_sha256(ir), generated, manifest,
                                            backend.native_header, tuple(backend.native_modules.items()),
                                            backend.native_entry))
                    self.assertEqual(outputs[0], outputs[1])

    def test_graph_aliases_cycles_extensions_and_locations_remain_independent(self):
        token = Token('id', 'value', 0, 5, 1, 1, 'source.crk')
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
        cloned.token.file = 'other.crk'
        cloned.children[0].attrs['resolved'] = Ty('u64')
        cloned.children.append(Node('extra', cloned.token))
        self.assertEqual(token.file, 'source.crk')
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


class CloneTests(unittest.TestCase):
    def node(self, name="x"):
        return Node("name", Token("id", name, 0, 1, 1, 1), name)

    def assert_copies(self, value):
        expected, copied = copy.deepcopy(value), clone_ast(value)
        self.assertEqual(graph(copied), graph(expected))
        self.assertEqual(graph(copied), graph(value))
        return copied

    def test_shared_containers_and_states_stay_shared(self):
        first, second = self.node("a"), self.node("b")
        second.token = first.token
        second.children = first.children
        second.attrs = first.attrs
        first.attrs["self"] = first
        first.attrs["children"] = first.children
        for order in ([first, second], [second, first]):
            copied = self.assert_copies(order)
            self.assertIs(copied[0].children, copied[1].children)
            self.assertIs(copied[0].attrs, copied[1].attrs)
            self.assertIs(copied[0].token, copied[1].token)
            self.assertIsNot(copied[0].attrs, first.attrs)
        for held in (vars(first), vars(first.token)):
            for order in ([first, held], [held, first]):
                copied = self.assert_copies(order)
                node, state = copied if order[0] is first else copied[::-1]
                self.assertIs(state, vars(node) if held is vars(first) else vars(node.token))
        third = self.node("c")
        third.__dict__ = vars(first)
        copied = self.assert_copies([first, third])
        self.assertIs(vars(copied[0]), vars(copied[1]))

    def test_extensions_and_unusual_shapes_keep_the_general_copy(self):
        extended = self.node(); extended.extra = [extended]
        reordered = self.node(); kind = reordered.kind; del reordered.kind; reordered.kind = kind
        odd = self.node(); odd.attrs = None; odd.children = (self.node(),)
        token = self.node(); token.token.note = ["mutable"]
        for value in (extended, reordered, odd, token): self.assert_copies([value, value])

    def test_programs_copy_alike_with_and_without_reference_counts(self):
        program = compile_source(PROGRAM)[0]
        lean = self.assert_copies(program)
        with patch.object(frontend, "_PRIVATE_REFERENCES", 0): general = clone_ast(program)
        self.assertEqual(graph(lean), graph(general))
        lean.children[0].attrs["mark"] = True
        self.assertNotIn("mark", program.children[0].attrs)

    @unittest.skipUnless(frontend._PRIVATE_REFERENCES, "needs CPython reference counts")
    def test_unshared_copy_checks_each_token_and_container_once(self):
        root = self.node("root")
        root.children = [self.node(str(i)) for i in range(20)]
        nodes = [root, *root.children]
        probes, counts = [], []

        class Counting(dict):
            def get(self, key, default=None):
                probes.append(key)
                return super().get(key, default)

        def private(value):
            counts.append(id(value))
            # The fixture has no aliases of the nodes' internal containers.
            return frontend._PRIVATE_REFERENCES

        with patch.object(frontend, "_references", private):
            copied = frontend._copy_owned(root, Counting())
        self.assertEqual(graph(copied), graph(root))
        for node in nodes:
            self.assertEqual(probes.count(id(node.token)), 1)
            self.assertEqual(counts.count(id(node.children)), 1)
            self.assertEqual(counts.count(id(node.attrs)), 1)

    @unittest.skipUnless(frontend._PRIVATE_REFERENCES, "needs CPython reference counts")
    def test_a_plain_copy_registers_only_nodes_and_tokens(self):
        root = self.node("root")
        root.children = [self.node(str(i)) for i in range(20)]
        lean, general = {}, {}
        frontend._copy_owned(root, lean)
        frontend._copy_value(root, general)
        self.assertEqual(len(lean), 2 * 21)
        self.assertEqual(len(general), 6 * 21)


if __name__ == '__main__':
    unittest.main()
