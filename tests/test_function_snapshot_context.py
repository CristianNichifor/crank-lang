"""Batch snapshots include per-function checked binding context."""
from dataclasses import fields, is_dataclass
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.ir.immutable_ir import (FunctionSnapshot, freeze_function, freeze_functions,
                          thaw_function, thaw_function_with_context)
from crank_lang.ir.ir_verify import verify_ir
from crank_lang.ir.ir import lower
from crank_lang.frontend.modules import compile_path


SOURCE = '''
fn borrowed_view(data: []i32) -> []i32 {
    let alias = data
    return alias
}
fn main() -> i32 {
    let value = 7
    return value
}
'''


def mutable_ids(value, seen=None):
    if seen is None:
        seen = set()
    if value is None or type(value) in (str, int, float, bool, bytes):
        return set()
    identity = id(value)
    if identity in seen:
        return set()
    seen.add(identity)
    if isinstance(value, dict):
        result, children = {identity}, [x for pair in value.items() for x in pair]
    elif isinstance(value, (list, set)):
        result, children = {identity}, value
    elif isinstance(value, (tuple, frozenset)):
        result, children = set(), value
    elif is_dataclass(value):
        result = set() if value.__dataclass_params__.frozen else {identity}
        children = [getattr(value, f.name) for f in fields(value)]
    else:
        result, children = {identity}, vars(value).values()
    for child in children:
        result.update(mutable_ids(child, seen))
    return result


class FunctionSnapshotContextTests(unittest.TestCase):
    def compile(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'main.crk'
            path.write_text(SOURCE)
            _, checker, diagnostics, _ = compile_path(path)
            self.assertEqual(diagnostics, [])
            return lower(checker)

    def test_batch_verifies_program_once_and_retains_requested_order(self):
        ir = self.compile()
        with patch('crank_lang.ir.immutable_ir.verify_ir', wraps=verify_ir) as verify:
            snapshots = freeze_functions(ir, ('main', 'borrowed_view'))
        self.assertEqual(verify.call_count, 1)
        self.assertEqual([snapshot.name for snapshot in snapshots], ['main', 'borrowed_view'])
        self.assertTrue(all(type(snapshot) is FunctionSnapshot for snapshot in snapshots))
        self.assertEqual(freeze_function(ir, 'borrowed_view').name, 'borrowed_view')

    def test_binding_and_summary_context_thaw_detached_with_exact_aliases(self):
        ir = self.compile()
        function = ir.functions['borrowed_view']
        snapshot, = freeze_functions(ir, ('borrowed_view',))
        first, first_bindings, first_summaries = thaw_function_with_context(snapshot)
        second, second_bindings, second_summaries = thaw_function_with_context(snapshot)

        self.assertEqual(first_summaries, {key: function.attrs[key] for key in (
            'return_origins', 'owner_effects', 'allocator_effects',
            'arena_return_params', 'native_callback_effects') if key in function.attrs})
        self.assertIs(first.attrs['return_origins'], first_summaries['return_origins'])
        self.assertEqual(first.attrs['return_origins'], [0])
        self.assertEqual(first_bindings, second_bindings)
        self.assertEqual(first_summaries, second_summaries)
        self.assertNotEqual(first_bindings, {})

        nodes = [*first.attrs['params'], *first.children]
        declared = {node.attrs['binding']: node for node in nodes if 'binding' in node.attrs}
        self.assertEqual({info['name'] for info in first_bindings.values()}, {'data', 'alias'})
        self.assertTrue(set(first_bindings) <= set(ir.binding_info))
        for identity, info in first_bindings.items():
            if identity in declared:
                self.assertIs(info['token'], declared[identity].token)

        self.assertTrue(mutable_ids(first).isdisjoint(mutable_ids(function)))
        self.assertTrue(mutable_ids(first_bindings).isdisjoint(mutable_ids(ir.binding_info)))
        self.assertTrue(mutable_ids(first).isdisjoint(mutable_ids(second)))
        self.assertTrue(mutable_ids(first_bindings).isdisjoint(mutable_ids(second_bindings)))
        first_bindings.clear()
        first.attrs['return_origins'].clear()
        self.assertTrue(second_bindings)
        self.assertEqual(second.attrs['return_origins'], [0])
        self.assertEqual(thaw_function(snapshot).attrs['return_origins'], [0])

    def test_compact_images_preserve_state_aliases_and_snapshot_context(self):
        from crank_lang.ir.immutable_ir import _CheckedGeneration, _ImageBuilder, _thaw_lowered_body, SnapshotError
        ir = self.compile()
        function = ir.functions['borrowed_view']
        function.attrs['token_state'] = vars(function.token)
        function.attrs['container_kinds'] = ([1], (2,), {3}, frozenset({4}))
        image = _ImageBuilder.capture(function)
        first = _thaw_lowered_body(image)
        second = _thaw_lowered_body(image)
        self.assertIs(first.attrs['token_state'], vars(first.token))
        self.assertIsNot(first.attrs['token_state'], second.attrs['token_state'])
        self.assertEqual(tuple(map(type, first.attrs['container_kinds'])),
                         (list, tuple, set, frozenset))
        expected = freeze_function(ir, 'borrowed_view')
        generation = _CheckedGeneration(ir, 'borrowed_view')
        function.attrs.clear()
        ir.binding_info.clear()
        self.assertEqual(generation.snapshot().graph, expected.graph)
        self.assertIs(generation.snapshot(), generation.snapshot())
        function.attrs['cycle'] = function
        with self.assertRaises(SnapshotError):
            _ImageBuilder.capture(function)
        function.attrs['cycle'] = object()
        with self.assertRaises(TypeError):
            _ImageBuilder.capture(function)

    def test_compact_image_encoder_matches_reference_builder(self):
        import marshal
        from crank_lang.ir.immutable_ir import _ImageBuilder, _function_capture_inputs, _image_payload

        def reference(*values):
            builder = _ImageBuilder()
            roots = tuple(builder.encode(value) for value in values)
            return marshal.dumps((roots, builder.graph))

        ir = self.compile()
        compared = 0
        for name, function in ir.functions.items():
            function.attrs['token_state'] = vars(function.token)
            function.attrs['container_kinds'] = ([1], (2,), {3}, frozenset({4}), {'k': [function.token]})
            inputs = _function_capture_inputs(ir, name)
            for values in ((function,), inputs):
                self.assertEqual(_image_payload(_ImageBuilder.capture(*values)), reference(*values), name)
                compared += 1
        self.assertGreater(compared, 2)

    def test_snapshot_payload_is_deeply_immutable_including_context(self):
        snapshot, = freeze_functions(self.compile(), ('borrowed_view',))
        seen = set()

        def visit(value):
            if value is None or type(value) in (str, int, float, bool, bytes):
                return
            if id(value) in seen:
                return
            seen.add(id(value))
            self.assertNotIsInstance(value, (dict, list, set))
            if isinstance(value, (tuple, frozenset)):
                children = value
            else:
                self.assertTrue(is_dataclass(value), type(value))
                self.assertTrue(value.__dataclass_params__.frozen, type(value))
                self.assertFalse(hasattr(value, '__dict__'))
                children = [getattr(value, item.name) for item in fields(value)]
            for child in children:
                visit(child)

        visit(snapshot)


if __name__ == '__main__':
    unittest.main()
