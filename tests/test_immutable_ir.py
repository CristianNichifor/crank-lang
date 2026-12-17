"""Function snapshots capture actual checked IR without authorizing reuse."""
from dataclasses import FrozenInstanceError, fields, is_dataclass
from pathlib import Path
import tempfile
import unittest

from crank_lang.backends.c.backend import CBackend
from crank_lang.frontend.frontend import Node, Token
from crank_lang.ir.immutable_ir import (SnapshotError, freeze_function, thaw_function,
                          thaw_function_with_context, FunctionSnapshot,
                          FrozenNode, FrozenOrderedMapping, FrozenSequence,
                          FrozenSet, Handle)
from crank_lang.ir.ir import lower
from crank_lang.frontend.modules import compile_path


SOURCE = '''import "base:mem"

error Error { include mem.Error }

type Pair {second:i32,first:i32}
fn inspect(bytes:ref Buffer(u8))->usize {return bytes.len}
fn work()->Error!usize {
    mut heap = system_allocator()
    let bytes = try buffer(u8,mut heap,2)
    let pair = Pair{second:2,first:1}
    assert_equal(pair.first,1)
    return inspect(ref bytes)
}
fn main()->i32 {return (work() catch 0) as i32}
'''


def bundle(ir):
    backend = CBackend(ir)
    source, manifest = backend.generate()
    return source, manifest, backend.native_header, dict(backend.native_modules), backend.native_entry


def mutable_ids(value, seen=None):
    """Find mutable objects by reachability, including metadata aliases."""
    if seen is None:
        seen = set()
    if value is None or type(value) in (str, int, float, bool, bytes):
        return set()
    identity = id(value)
    if identity in seen:
        return set()
    seen.add(identity)
    if isinstance(value, dict):
        descendants = [v for pair in value.items() for v in pair]
        result = {identity}
    elif isinstance(value, (list, tuple, set, frozenset)):
        descendants = value
        result = {identity} if isinstance(value, (list, set)) else set()
    elif is_dataclass(value):
        descendants = [getattr(value, f.name) for f in fields(value)]
        result = set() if value.__dataclass_params__.frozen else {identity}
    else:
        raise AssertionError(f'Unrecognized snapshot/IR value {type(value)}')
    for child in descendants:
        result.update(mutable_ids(child, seen))
    return result


class ImmutableIRTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'main.crk'
        self.path.write_text(SOURCE)

    def compile(self):
        _, checker, diagnostics, _ = compile_path(self.path)
        self.assertEqual(diagnostics, [])
        return lower(checker)

    def assert_deeply_immutable(self, snapshot):
        seen = set()
        def visit(value):
            if value is None or type(value) in (str, int, float, bool, bytes):
                return
            if id(value) in seen:
                return
            seen.add(id(value))
            self.assertNotIsInstance(value, (dict, list, set, Node, Token))
            if isinstance(value, (tuple, frozenset)):
                descendants = value
            else:
                self.assertTrue(is_dataclass(value), type(value))
                self.assertTrue(value.__dataclass_params__.frozen, type(value))
                descendants = [getattr(value, f.name) for f in fields(value)]
                # Frozen records expose no ordinary writable instance dictionary.
                if hasattr(value, '__dict__'):
                    self.fail(f'snapshot retains writable __dict__: {type(value)}')
            for child in descendants:
                visit(child)
        visit(snapshot)

    def test_snapshot_is_deeply_immutable_and_detached_from_builder_aliases(self):
        ir = self.compile()
        fn = ir.functions['work']
        shared = ['source', {'analysis': [1, 2]}]
        fn.attrs['snapshot_metadata'] = {'left': shared, 'right': shared}
        retained_children, retained_attrs = fn.children, fn.attrs
        snapshot = freeze_function(ir, 'work')
        self.assert_deeply_immutable(snapshot)
        expected = thaw_function(snapshot).dump()
        shared[1]['analysis'].append(999)
        shared.append('mutated')
        retained_attrs['snapshot_metadata']['third'] = ['new']
        retained_attrs['params'].append(fn)
        retained_children.clear()
        fn.token.file = 'mutated.crk'
        fn.token.line = 999
        self.assertEqual(thaw_function(snapshot).dump(), expected)
        self.assert_deeply_immutable(snapshot)

    def test_each_thaw_owns_mutable_descendants_and_preserves_aliases_and_order(self):
        ir = self.compile()
        fn = ir.functions['work']
        shared = ['origin', {'binding': [1, 2]}]
        fn.attrs['snapshot_metadata'] = {'second': shared, 'first': shared}
        snapshot = freeze_function(ir, 'work')
        first, second = thaw_function(snapshot), thaw_function(snapshot)
        self.assertEqual(first.dump(), fn.dump())
        self.assertEqual(second.dump(), fn.dump())
        for thawed in (first, second):
            self.assertEqual(list(thawed.attrs), list(fn.attrs))
            metadata = thawed.attrs['snapshot_metadata']
            self.assertEqual(list(metadata), ['second', 'first'])
            self.assertIs(metadata['second'], metadata['first'])
            self.assertEqual(vars(thawed.token), vars(fn.token))
        self.assertTrue(mutable_ids(first).isdisjoint(mutable_ids(fn)))
        self.assertTrue(mutable_ids(first).isdisjoint(mutable_ids(second)))
        first.attrs['snapshot_metadata']['second'][1]['binding'].clear()
        first.children.clear()
        self.assertEqual(second.dump(), fn.dump())
        self.assertEqual(thaw_function(snapshot).dump(), fn.dump())

    def test_snapshot_root_and_nested_records_reject_attribute_mutation(self):
        snapshot = freeze_function(self.compile(), 'work')
        root = snapshot.resolve(snapshot.root)
        nested = snapshot.resolve(root.fields)
        for record, field, replacement in (
            (snapshot, 'name', 'poison'),
            (root, 'fields', snapshot.root),
            (nested, 'items', ()),
        ):
            with self.subTest(record=type(record).__name__):
                with self.assertRaises(FrozenInstanceError):
                    setattr(record, field, replacement)

    def test_snapshot_boundary_revalidates_trusted_record_payloads(self):
        def raw(record_type, **attributes):
            record = object.__new__(record_type)
            for name, value in attributes.items():
                object.__setattr__(record, name, value)
            return record

        base = (raw(FrozenNode, fields=Handle(1)),
                FrozenOrderedMapping(()), FrozenOrderedMapping(()),
                FrozenOrderedMapping(()))
        malformed = (
            raw(FrozenSequence, kind='list', items=([1],)),
            raw(FrozenSequence, kind='unsupported', items=()),
            raw(FrozenOrderedMapping, items=((Handle(99), 1),)),
            raw(FrozenOrderedMapping, items=((Handle(99),),)),
            raw(FrozenOrderedMapping, items=(([], 1),)),
            raw(FrozenSet, kind='set', items=frozenset((Handle(99),))),
        )
        for record in malformed:
            with self.subTest(record=type(record).__name__, value=record):
                with self.assertRaises((TypeError, SnapshotError)):
                    FunctionSnapshot('work', Handle(0), Handle(2), Handle(3), base + (record,))

    def test_thaw_preserves_alias_to_token_state_without_sharing_with_builder(self):
        ir = self.compile()
        fn = ir.functions['work']
        fn.attrs['token_state_alias'] = vars(fn.token)
        snapshot = freeze_function(ir, 'work')
        first, second = thaw_function(snapshot), thaw_function(snapshot)
        self.assertIs(first.attrs['token_state_alias'], vars(first.token))
        self.assertIs(second.attrs['token_state_alias'], vars(second.token))
        self.assertIsNot(first.attrs['token_state_alias'], vars(fn.token))
        self.assertIsNot(first.attrs['token_state_alias'], second.attrs['token_state_alias'])
        first.attrs['token_state_alias']['line'] = 999
        self.assertEqual(first.token.line, 999)
        self.assertEqual(second.token.line, fn.token.line)
        self.assertEqual(thaw_function(snapshot).token.line, fn.token.line)

    def test_snapshot_captures_binding_metadata_with_node_aliases(self):
        ir = self.compile()
        fn = ir.functions['work']
        snapshot = freeze_function(ir, 'work')
        thawed, bindings, summaries = thaw_function_with_context(snapshot)
        self.assertEqual(summaries, {key: fn.attrs[key] for key in (
            'owner_effects', 'allocator_effects') if key in fn.attrs})
        by_binding = {node.attrs['binding']: node
                      for node in [*thawed.attrs['params'], *thawed.children]
                      if 'binding' in node.attrs}
        self.assertTrue(bindings)
        self.assertTrue(set(bindings) <= set(ir.binding_info))
        for identity, info in bindings.items():
            if identity in by_binding:
                self.assertIs(info['token'], by_binding[identity].token)
        self.assertIsNot(bindings, ir.binding_info)
        self.assertTrue(mutable_ids(thawed).isdisjoint(mutable_ids(fn)))
        self.assertTrue(mutable_ids(bindings).isdisjoint(mutable_ids(ir.binding_info)))

    def test_unsupported_and_cyclic_metadata_fail_without_poisoning_later_freeze(self):
        ir = self.compile()
        fn = ir.functions['work']
        fn.attrs['unsupported_snapshot_value'] = object()
        with self.assertRaises(TypeError):
            freeze_function(ir, 'work')
        del fn.attrs['unsupported_snapshot_value']
        cyclic = []
        cyclic.append(cyclic)
        fn.attrs['cyclic_snapshot_value'] = cyclic
        with self.assertRaises(SnapshotError):
            freeze_function(ir, 'work')
        del fn.attrs['cyclic_snapshot_value']
        snapshot = freeze_function(ir, 'work')
        self.assertEqual(thaw_function(snapshot).dump(), fn.dump())

    def test_thawed_function_in_fresh_program_preserves_c_and_program_metadata(self):
        original = self.compile()
        snapshot = freeze_function(original, 'work')
        expected = bundle(original)
        # Replacement is deliberately local; this is still a fully fresh check/lower.
        fresh = self.compile()
        old = fresh.functions['work']
        metadata_before = (dict(fresh.source_inputs), dict(fresh.analysis_stats),
                           list(fresh.records['Pair'].attrs),
                           [field.value for field in fresh.records['Pair'].children])
        replacement = thaw_function(snapshot)
        fresh.functions['work'] = replacement
        fresh.program.children[:] = [replacement if node is old else node
                                     for node in fresh.program.children]
        self.assertIs(fresh.functions['work'], next(node for node in fresh.program.children
                      if node.kind == 'fn' and node.value == 'work'))
        self.assertEqual(bundle(fresh), expected)
        self.assertEqual((dict(fresh.source_inputs), dict(fresh.analysis_stats),
                          list(fresh.records['Pair'].attrs),
                          [field.value for field in fresh.records['Pair'].children]), metadata_before)
        self.assertEqual(metadata_before[3], ['second', 'first'])


if __name__ == '__main__':
    unittest.main()
