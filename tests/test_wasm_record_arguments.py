"""Proof checks for passing a private integer record without a snapshot."""
from copy import deepcopy
from pathlib import Path
import unittest

from crank_lang.backends.direct_wasm.direct_wasm_memory import private_records, reads_private_record
from crank_lang.backends.shared.function_index import FunctionIndex
from crank_lang.frontend.frontend import Node, Ty
from crank_lang.semantics.place_addresses import address_taken_bindings
from tools.checks.conformance import checked


class RecordArguments(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ir = checked(Path(__file__).parent / 'pass' / 'bytes-search.crk')
        caller = cls.ir.functions['main']
        cls.index = FunctionIndex(caller)
        cls.taken = address_taken_bindings(caller, cls.ir, index=cls.index)
        cls.calls = {}
        for call in cls.index.uses:
            if call.kind == 'call':
                name, args = cls.ir.call_parts(call)
                if '__Iterable__Split__' in name and len(args) == 2:
                    cls.calls[name.rsplit('__', 1)[-1]] = cls.ir.functions[name], args

    def private(self, *, taken=(), owner=False):
        return private_records(self.index, self.taken.union(taken), self.ir.records, lambda ty: owner)

    def test_lowered_cursor_is_read_in_place_only_while_private(self):
        self.assertEqual(set(self.calls), {'has_item', 'item', 'advance'})
        for fn, args in self.calls.values():
            with self.subTest(method=fn.value):
                self.assertTrue(reads_private_record(fn, args, self.private(), self.ir))
                binding = args[-1].attrs['binding']
                self.assertNotIn(binding, self.private(taken={binding}))
                self.assertNotIn(binding, self.private(owner=True))

    def test_mutable_alias_and_non_integer_field_stay_in_memory(self):
        _, args = self.calls['item']
        binding = args[-1].attrs['binding']
        index = deepcopy(self.index)
        declaration = next(node for node in index.binds if node.attrs.get('binding') == binding)
        declaration.attrs['borrow_alias'] = True
        self.assertNotIn(binding, private_records(index, self.taken, self.ir.records, lambda ty: False))
        name = args[-1].attrs['resolved'].name
        record = deepcopy(self.ir.records[name])
        record.children[-1].attrs['type'] = Ty('slice', Ty('u8'))
        self.assertNotIn(binding, private_records(self.index, self.taken, {name: record}, lambda ty: False))

    def test_later_operand_alias_and_changed_parameter_require_snapshots(self):
        fn, args = deepcopy(self.calls['item'])
        private = self.private()
        self.assertFalse(reads_private_record(fn, [args[-1], args[-1]], private, self.ir))
        fn.attrs['params'].reverse()
        self.assertFalse(reads_private_record(fn, args[::-1], private, self.ir))
        fn.attrs['params'].reverse()
        fn.attrs['params'][-1].attrs['mutable'] = True
        self.assertFalse(reads_private_record(fn, args, private, self.ir))
        fn.attrs['params'][-1].attrs.update(mutable=False, type=Ty('other'))
        self.assertFalse(reads_private_record(fn, args, private, self.ir))

    def test_writes_address_taking_and_arbitrary_calls_require_snapshots(self):
        for kind in ('assign', 'prefix', 'call'):
            fn, args = deepcopy(self.calls['advance'])
            use = Node(kind, fn.token, 'ref', [args[-1]])
            if kind == 'call':
                use.children.insert(0, Node('name', fn.token, 'observe'))
            fn.children.insert(0, use)
            with self.subTest(kind=kind):
                self.assertFalse(reads_private_record(fn, args, self.private(), self.ir))
