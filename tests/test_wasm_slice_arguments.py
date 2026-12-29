"""Direct Wasm slice storage decisions, without constructing a module."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, sentinel

from crank_lang.backends.direct_wasm.direct_wasm_memory import MemoryEmitter
from crank_lang.frontend.frontend import Node, Ty
from crank_lang.ir.ir import ProgramIR


SLICE = Ty('slice', Ty('u8'))
PAIR = Ty('Pair')


class SliceArguments(unittest.TestCase):
    def setUp(self):
        field = Node('field', None, 'left', attrs={'type': SLICE})
        record = Node('type', None, 'Pair', [field])
        self.ir = ProgramIR(records={'Pair': record})
        self.em = object.__new__(MemoryEmitter)
        self.em.backend = SimpleNamespace(ir=self.ir, functions={'next', 'sum'}, internal_results=set(), audit_ir=False)
        self.em.owns = Mock(return_value=False)
        self.em.invoke = Mock(return_value=sentinel.direct)
        self.em.transfer = Mock(return_value=sentinel.copy)
        self.em.params = []
        self.em.address_taken = set()
        self.em.private_records = set()

    def test_exact_slice_result_uses_new_binding_slot(self):
        self.ir.functions['next'] = Node('function', None, 'next')
        init = Node('call', None, children=[Node('name', None, 'next')], attrs={'resolved': SLICE})
        self.assertIs(self.em.initialize_binding(sentinel.slot, init, SLICE), sentinel.direct)
        self.em.invoke.assert_called_once_with(init, into=sentinel.slot)
        self.em.transfer.assert_not_called()

    def test_indirect_intrinsic_and_adapted_results_keep_borrowing_path(self):
        self.ir.functions['next'] = Node('function', None, 'next')
        for name, result, attrs in [('next', SLICE, {'indirect': True}), ('view', SLICE, {}),
                                    ('next', Ty('array', Ty('u8'), 4), {})]:
            init = Node('call', None, children=[Node('name', None, name)], attrs={'resolved': result, **attrs})
            self.assertIs(self.em.initialize_binding(sentinel.slot, init, SLICE), sentinel.copy)
        self.em.invoke.assert_not_called()

    def member_call(self, binding=None, extra=False, using=None):
        root = Node('name', None, 'pair', attrs={'resolved': PAIR, 'binding': 7})
        decl = Node('bind', None, 'pair', attrs={'binding': 7, 'mutable': False, **(binding or {})})
        self.em.fn = Node('function', None, 'caller', [decl])
        self.em.__dict__.pop('immutable_binding_set', None)
        member = Node('member', None, 'left', [root], {'resolved': SLICE})
        args = [member]
        params = [Node('param', None, 'bytes', attrs={'type': SLICE, 'mutable': False})]
        if extra:
            args.append(Node('literal', None, 1, attrs={'resolved': Ty('i32')}))
            params.append(Node('param', None, 'n', attrs={'type': Ty('i32'), 'mutable': False}))
        self.ir.functions['sum'] = Node('function', None, 'sum', attrs={'params': params, 'using': using})
        call = Node('call', None, children=[Node('name', None, 'sum'), *args], attrs={'resolved': Ty('u64')})
        self.em.place = Mock(return_value=sentinel.member)
        self.em.argument = Mock(return_value=sentinel.copy)
        self.em.plain_call = lambda node, name, parts, dest: parts[0]
        return self.em.invoke_call(call)

    def test_unaddressed_local_member_is_a_stable_descriptor(self):
        self.assertIs(self.member_call(), sentinel.member)
        self.em.argument.assert_not_called()

    def test_unstable_storage_and_other_operands_keep_snapshot(self):
        self.assertIs(self.member_call({'mutable': True}), sentinel.copy)
        self.assertIs(self.member_call({'borrow_alias': True}), sentinel.copy)
        self.assertIs(self.member_call(extra=True), sentinel.copy)
        self.assertIs(self.member_call(using='IO'), sentinel.copy)
        self.em.address_taken.add(7)
        self.assertIs(self.member_call(), sentinel.copy)
        self.em.address_taken.clear()
        self.em.params = [Node('param', None, 'pair', attrs={'binding': 7, 'mutable': False})]
        self.assertIs(self.member_call(), sentinel.copy)
        self.em.params = []
        self.em.owns.return_value = True
        self.assertIs(self.member_call(), sentinel.copy)
