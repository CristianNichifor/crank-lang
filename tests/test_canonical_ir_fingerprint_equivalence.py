"""Differential tests: canonical_ir_sha256 against its frozen pre-optimization form.

``reference_canonical_ir_sha256`` is the traversal as it stood before frames were
buffered and str/int leaves were framed directly. It is kept verbatim so every
change to the benchmark's fingerprint has to stay byte-for-byte equal to it, or
change this file on purpose.
"""
import copy
import hashlib
import json
import math
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools.bench import benchmark_scalability as scaling
from tools.bench import benchmark_semantic_session as bench

_SHA256 = hashlib.sha256  # The recorder below replaces hashlib.sha256 while a stream is captured.


def reference_canonical_ir_sha256(ir):
    """Stream complete supported IR graphs, preserving aliases without repr.

    Object numbers follow deterministic insertion-order traversal. Active backedges
    fail closed; repeated completed objects emit references rather than duplicate
    potentially large subgraphs. No semantic/dynamic record fields are omitted.
    """
    from crank_lang.semantics.affine import Affine
    from crank_lang.frontend.frontend import Node, StaticTable, Token, Ty
    from crank_lang.ir.ir import ProgramIR
    allowed = (ProgramIR, Node, Token, Ty, Affine, StaticTable)
    digest = hashlib.sha256()
    seen, active = {}, set()

    def emit(value):
        data = value.encode('utf-8')
        digest.update(str(len(data)).encode('ascii') + b':' + data)

    def key(value):
        if value is None or type(value) in (str, int, bool):
            return [type(value).__name__, value]
        if type(value) is float and math.isfinite(value):
            return ['float', value.hex()]
        if type(value) is bytes:
            return ['bytes', value.hex()]
        if type(value) is tuple:
            return ['tuple', [key(v) for v in value]]
        if type(value) is frozenset:
            return ['frozenset', sorted((key(v) for v in value), key=encoded_key)]
        if type(value) in (Ty, Affine):
            return [type(value).__name__, [[k, key(v)] for k, v in sorted(vars(value).items())]]
        raise TypeError('Unsupported canonical key: ' + type(value).__name__)

    def encoded_key(value):
        return json.dumps(value, separators=(',', ':'), ensure_ascii=True)

    def visit(value):
        if value is None or type(value) in (str, int, bool, bytes, float, Ty, Affine):
            emit(encoded_key(key(value)))
            return
        if type(value) in (tuple, frozenset):
            try:
                immutable = key(value)
            except TypeError:
                pass  # Mutable descendants still participate in graph aliases.
            else:
                emit(encoded_key(immutable))
                return
        if type(value) not in allowed + (dict, list, tuple, set, frozenset):
            raise TypeError('Unsupported IR field: ' + type(value).__name__)
        identity = id(value)
        if identity in active:
            raise ValueError('Cycle in canonical IR graph')
        if identity in seen:
            emit('ref'); emit(str(seen[identity]))
            return
        seen[identity] = len(seen)
        active.add(identity)
        emit(type(value).__name__); emit(str(seen[identity]))
        if type(value) in allowed:
            visit({name: getattr(value, name) for name in StaticTable.__slots__} if type(value) is StaticTable else vars(value))
        elif type(value) is dict:
            emit(str(len(value)))
            for k in value:
                visit(k); visit(value[k])
        else:
            emit(str(len(value)))
            items = sorted(value, key=lambda k: encoded_key(key(k))) if type(value) in (set, frozenset) else value
            for child in items:
                visit(child)
        active.remove(identity)

    visit(ir)
    return digest.hexdigest()


class _Recorder:
    """Stands in for the digest so the hashed bytes themselves can be compared."""
    def __init__(self):
        self.chunks = []

    def update(self, data):
        self.chunks.append(bytes(data))

    def hexdigest(self):
        return _SHA256(b''.join(self.chunks)).hexdigest()


def _stream(function, ir):
    recorder = _Recorder()
    with patch.object(hashlib, 'sha256', return_value=recorder):
        digest = function(ir)
    return b''.join(recorder.chunks), digest


def _outcome(function, ir):
    try:
        return ('digest', function(ir))
    except Exception as error:  # The error is part of the contract being compared.
        return (type(error).__name__, str(error))


def _program(**fields):
    from crank_lang.ir.ir import ProgramIR
    ir = ProgramIR()
    for name, value in fields.items():
        setattr(ir, name, value)
    return ir


class CanonicalFingerprintEquivalenceTests(unittest.TestCase):
    def assert_same_stream(self, ir, label=None):
        expected, expected_digest = _stream(reference_canonical_ir_sha256, ir)
        actual, actual_digest = _stream(bench.canonical_ir_sha256, ir)
        self.assertEqual(actual, expected, label)
        self.assertEqual(actual_digest, expected_digest, label)
        self.assertEqual(bench.canonical_ir_sha256(ir), reference_canonical_ir_sha256(ir), label)
        self.assertEqual(bench.canonical_ir_sha256(ir), hashlib.sha256(expected).hexdigest(), label)

    def static_tables(self, ir):
        from crank_lang.frontend.frontend import StaticTable
        found, seen, pending = set(), set(), [ir]
        while pending:
            value = pending.pop()
            if id(value) in seen or isinstance(value, (str, int, float, bytes, type(None))):
                continue
            seen.add(id(value))
            if type(value) is StaticTable:
                found.add(id(value))
            elif isinstance(value, dict):
                pending.extend(value); pending.extend(value.values())
            elif isinstance(value, (list, tuple, set, frozenset)):
                pending.extend(value)
            elif hasattr(value, '__dict__'):
                pending.append(vars(value))
        return len(found)

    def test_generated_session_workload_states_hash_the_same_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            workload = scaling.generate_workload(work, 'small', lines=600, modules=3)
            digests = []
            for scenario in ('cold', 'leaf-body', 'public-interface'):
                scaling.mutate(work, scenario)
                for compile_ in (bench.compile_fresh, bench.compile_fresh_stable):
                    ir = compile_(workload.source)
                    # Each StaticTable's field dictionary is temporary and numbered by id(), so
                    # with two or more tables neither traversal is a function of the graph.
                    self.assertLessEqual(self.static_tables(ir), 1, scenario)
                    self.assert_same_stream(ir, scenario)
                    digests.append(bench.canonical_ir_sha256(ir))
        self.assertEqual(len(set(digests[0::2])), 3)  # Each edit still changes the fingerprint.

    def test_checked_program_with_constants_and_records_hashes_the_same_bytes(self):
        from tools.checks.conformance import checked
        with tempfile.TemporaryDirectory() as directory:
            entry = Path(directory) / 'main.crk'
            entry.write_text(
                'type Pair { first: i32, second: f64 }\n'
                'const PRIMES: [4]i32 = [4]i32 { 2, 3, 5, 7 }\n'
                'fn pick(n: usize)->i32 { return PRIMES[n] }\n'
                'fn main()->i32 { let pair = Pair { first: pick(1), second: 1.5 } '
                'print("caf\u00e9") return pair.first }\n', encoding='utf-8')
            ir = checked(entry)
        self.assertEqual(self.static_tables(ir), 1)  # One table: its fields are in the stream.
        self.assert_same_stream(ir)
        changed = copy.deepcopy(ir)
        changed.functions['main'].token.col += 1
        self.assert_same_stream(changed)
        self.assertNotEqual(bench.canonical_ir_sha256(changed), bench.canonical_ir_sha256(ir))

    def test_every_supported_leaf_and_container_shape_hashes_the_same_bytes(self):
        from crank_lang.frontend.frontend import Node, StaticTable, Token, Ty
        from crank_lang.semantics.affine import Affine
        token = Token('name', 'caf\u00e9', 3, 7, 2, 5, 'dir/main.crk')
        strings = ['', 'plain', '"quoted"\\', '\x00\x1f\x7f\n\t', '\u00e9\u2028\uffff',
                   '\U0001f600', '\ud800 lone', 'x' * 5000]
        ints = [0, 1, -1, 255, 2 ** 63, -2 ** 64, 10 ** 400]
        floats = [0.0, -0.0, 1.5, -2.25e-300, sys.float_info.max]
        sized = Ty('array', elem=Ty('i32'), size=Affine(2, (('n', 3),)), args=(Ty('u8'), Ty('bool')))
        mutable_in_tuple = ([1, 'a'], {'k': (1, 2)}, token)
        node = Node('literal', token, 7, [Node('name', token, 'x')], {'ty': sized, 1: 'int key',
                                                                      True: 'bool key', None: 'none key'})
        table = StaticTable('t', sized, (1, 2, 3), key=('main', 't'))
        shapes = {
            'strings': strings, 'ints': ints, 'floats': floats, 'bools': [True, False, None],
            'bytes': [b'', b'\x00\xff', bytes(range(256))],
            'equal across types': [1, True, 1.0, '1', b'1', 0, False, 0.0, -0.0],
            'types': [sized, Ty('i32'), Affine(), Affine(-1, (('a', 1), ('b', -2)))],
            'tuples': [(), (1, 'a', None, 2.5, b'z'), ((1, (2, (3,))),), (sized, frozenset({1, 'a'}))],
            'sets': [set(), {3, 1, 2}, {'b', 'a', 1, 2.5, None, (1, 2)}, frozenset(), frozenset({'x', 2, True})],
            'mutable descendants': [mutable_in_tuple, mutable_in_tuple, (mutable_in_tuple,)],
            'aliases': [node, node, token, node.attrs, vars(node), table, table, vars(token)],
            'record state before its record': [vars(Token('k', 't', 0, 1, 1, 1))],
            'nested': {'a': [{'b': [[[], {}], ()]}], ('tuple', 1): {2: {3.5: [None]}}},
            'wide': list(range(10000)) + [str(n) for n in range(10000)],
        }
        for label, value in shapes.items():
            with self.subTest(shape=label):
                self.assert_same_stream(_program(functions={'shape': value}), label)
        self.assert_same_stream(_program(functions=shapes, statics=[table], binding_info=dict(shapes)))
        for root in (None, 'text', 7, True, 2.5, b'b', (), (1, [2]), [1], {'a': 1}, {1, 2}, sized, token, node, table):
            with self.subTest(root=repr(root)[:40]):
                self.assert_same_stream(root)

    def test_dynamic_record_fields_and_reordering_hash_the_same_bytes(self):
        from crank_lang.frontend.frontend import Node, Token
        token = Token('number', '7', 0, 1, 1, 1)
        node = Node('literal', token, 7)
        node.future_field = {'nested': [token]}
        token.future_token_field = ('x', 1)
        first = _program(functions={'a': node, 'b': node}, future_state=[node])
        self.assert_same_stream(first)
        reordered = _program(functions={'b': node, 'a': node}, future_state=[node])
        self.assert_same_stream(reordered)
        self.assertNotEqual(bench.canonical_ir_sha256(first), bench.canonical_ir_sha256(reordered))
        unshared = _program(functions={'a': node, 'b': copy.deepcopy(node)}, future_state=[node])
        self.assert_same_stream(unshared)
        self.assertNotEqual(bench.canonical_ir_sha256(first), bench.canonical_ir_sha256(unshared))

    def test_batch_and_cache_bounds_do_not_change_the_bytes(self):
        from crank_lang.frontend.frontend import Node, Token
        token = Token('number', '7', 0, 1, 1, 1)
        ir = _program(functions={str(n): Node('literal', token, n, [], {'text': 'v' + str(n % 7)})
                                 for n in range(300)})
        expected, expected_digest = _stream(reference_canonical_ir_sha256, ir)
        for batch, cache in ((1, 0), (1, 1), (2, 3), (7, 1 << 16), (10 ** 9, 0)):
            with self.subTest(batch=batch, cache=cache), \
                    patch.object(bench, '_CANONICAL_FRAME_BATCH', batch), \
                    patch.object(bench, '_CANONICAL_FRAME_CACHE', cache):
                self.assertEqual(_stream(bench.canonical_ir_sha256, ir), (expected, expected_digest))

    def test_malformed_graphs_fail_the_same_way(self):
        from collections import OrderedDict
        from enum import IntEnum
        from crank_lang.frontend.frontend import Node, StaticTable, Token, Ty
        from crank_lang.semantics.affine import Affine

        class Text(str): pass
        class Number(int): pass
        class Fields(dict): pass
        class Items(list): pass
        class Pair(tuple): pass
        class Level(IntEnum):
            LOW = 1

        token = Token('number', '7', 0, 1, 1, 1)
        cyclic_list = []
        cyclic_list.append(cyclic_list)
        cyclic_dict = {}
        cyclic_dict['self'] = cyclic_dict
        cyclic_node = Node('literal', token, 7)
        cyclic_node.children.append(cyclic_node)
        through_tuple = []
        through_tuple.append((through_tuple,))
        own_state = Node('literal', token, 7)
        own_state.attrs['state'] = vars(own_state)
        exotic_state = Node('literal', token, 7)
        exotic_state.__dict__ = OrderedDict(vars(exotic_state))
        bad_type = Ty('i32')
        object.__setattr__(bad_type, 'size', [1])
        bad_affine = Affine()
        object.__setattr__(bad_affine, 'terms', [('n', 1)])
        unset_slot = StaticTable('t', Ty('i32'), (1,))
        del unset_slot.symbol
        cases = {
            'object': object(), 'str subclass': Text('x'), 'int subclass': Number(3), 'enum': Level.LOW,
            'dict subclass': Fields(a=1), 'list subclass': Items([1]), 'tuple subclass': Pair((1,)),
            'ordered dict': OrderedDict(a=1), 'complex': 1j, 'bytearray': bytearray(b'x'),
            'memoryview': memoryview(b'x'), 'range': range(3), 'type': int, 'function': len,
            'nan': math.nan, 'inf': math.inf, '-inf': -math.inf,
            'nan in tuple': (1, math.nan), 'nan in frozenset': frozenset({math.inf}),
            'nan in set': {math.nan}, 'object in tuple': (1, object()), 'object in set': {object()},
            'unsupported dict key': {object(): 1}, 'unsupported key subclass': {Text('k'): 1},
            'unsupported dict value': {'k': Number(1)}, 'huge int': 10 ** 5000,
            'huge int value': {'k': 10 ** 5000}, 'huge int key': {10 ** 5000: 'k'},
            'huge int in tuple': (10 ** 5000,), 'cyclic list': cyclic_list, 'cyclic dict': cyclic_dict,
            'cyclic node': cyclic_node, 'cycle through tuple': through_tuple,
            'record containing its own state': own_state, 'exotic record state': exotic_state,
            'mutable type field': bad_type, 'mutable affine field': bad_affine,
            'mutable type field in tuple': (bad_type,), 'unset slot': unset_slot,
            'after valid prefix': ['ok', 1, {'fine': [token]}, object()],
        }
        for label, value in cases.items():
            for root in (value, _program(functions={'case': value}), _program(future=[token, {'deep': value}])):
                with self.subTest(case=label, root=type(root).__name__):
                    expected = _outcome(reference_canonical_ir_sha256, root)
                    self.assertNotEqual(expected[0], 'digest', label)
                    self.assertEqual(_outcome(bench.canonical_ir_sha256, root), expected)
        cyclic_program = _program()
        cyclic_program.future_cycle = cyclic_program
        self.assertEqual(_outcome(bench.canonical_ir_sha256, cyclic_program),
                         _outcome(reference_canonical_ir_sha256, cyclic_program))
        self.assertEqual(_outcome(bench.canonical_ir_sha256, cyclic_program)[0], 'ValueError')

    def test_failed_traversal_leaves_the_next_call_unaffected(self):
        ir = _program(functions={'a': ['x', 1, {'k': 'v'}]})
        expected = reference_canonical_ir_sha256(ir)
        self.assertEqual(_outcome(bench.canonical_ir_sha256, _program(functions={'a': ['x', object()]}))[0],
                         'TypeError')
        self.assertEqual(bench.canonical_ir_sha256(ir), expected)


if __name__ == '__main__':
    unittest.main()
