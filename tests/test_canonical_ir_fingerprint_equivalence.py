"""Differential tests: canonical_ir_sha256 against its frozen pre-optimization form.

``reference_canonical_ir_sha256`` is the traversal as it stood before frames were
buffered and str/int leaves were framed directly. It is kept verbatim so every
change to the benchmark's fingerprint has to stay byte-for-byte equal to it, or
change this file on purpose.

One purposeful change: the reference can retain each StaticTable's field dictionary.
The frozen traversal numbers that temporary dictionary by id() and then frees it, so
a later table's dictionary can reuse the address and be written as a reference to the
earlier table's fields. With at most one table expanded that cannot happen and the
frozen and retaining traversals are the same function. With more, only the retaining
one is a function of the graph, and it is the encoding the benchmark must produce.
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


def reference_canonical_ir_sha256(ir, retained=None):
    """Stream complete supported IR graphs, preserving aliases without repr.

    Object numbers follow deterministic insertion-order traversal. Active backedges
    fail closed; repeated completed objects emit references rather than duplicate
    potentially large subgraphs. No semantic/dynamic record fields are omitted.

    With ``retained`` left as None this is the frozen traversal. Given a list, every
    record's field dictionary is appended to it, which keeps the temporary ones alive.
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
            fields = {name: getattr(value, name) for name in StaticTable.__slots__} if type(value) is StaticTable else vars(value)
            if retained is not None:
                retained.append(fields)
            visit(fields)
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


def retaining_canonical_ir_sha256(ir):
    """The frozen traversal with distinct numbers for distinct StaticTables' fields."""
    return reference_canonical_ir_sha256(ir, [])


def _stream(function, ir):
    recorder = _Recorder()
    with patch.object(hashlib, 'sha256', return_value=recorder):
        digest = function(ir)
    return b''.join(recorder.chunks), digest


def _frames(stream):
    """Split a hashed stream back into its ``<utf8 length>:<text>`` frames."""
    frames, at = [], 0
    while at < len(stream):
        colon = stream.index(b':', at)
        end = colon + 1 + int(stream[at:colon])
        frames.append(stream[colon + 1:end].decode('utf-8'))
        at = end
    return frames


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
        """The benchmark matches the retaining reference for any number of tables.

        The frozen traversal is compared as well wherever it is a function of the graph,
        which is when at most one StaticTable is reachable.
        """
        expected, expected_digest = _stream(retaining_canonical_ir_sha256, ir)
        if self.static_tables(ir) <= 1:
            self.assertEqual(_stream(reference_canonical_ir_sha256, ir), (expected, expected_digest), label)
            self.assertEqual(bench.canonical_ir_sha256(ir), reference_canonical_ir_sha256(ir), label)
        actual, actual_digest = _stream(bench.canonical_ir_sha256, ir)
        self.assertEqual(actual, expected, label)
        self.assertEqual(actual_digest, expected_digest, label)
        self.assertEqual(bench.canonical_ir_sha256(ir), retaining_canonical_ir_sha256(ir), label)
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

    def tables(self, count, prefix='t'):
        from crank_lang.frontend.frontend import StaticTable, Ty
        return [StaticTable(prefix + str(n), Ty('array', elem=Ty('i32'), size=2), (n, n + 1), key=('main', prefix + str(n)))
                for n in range(count)]

    def test_every_static_table_contributes_its_own_fields(self):
        import gc
        for count in (2, 3, 17, 300):
            with self.subTest(tables=count):
                tables = self.tables(count)
                ir = _program(statics=tables)
                self.assertEqual(self.static_tables(ir), count)
                self.assert_same_stream(ir)
                stream, digest = _stream(bench.canonical_ir_sha256, ir)
                frames = _frames(stream)
                self.assertEqual(frames.count('StaticTable'), count)
                self.assertNotIn('ref', frames)  # Distinct tables never refer to each other's fields.
                for table in tables:
                    self.assertEqual(frames.count(json.dumps(['str', table.symbol], separators=(',', ':'))), 1)
                # The stream does not depend on which addresses the allocator hands out.
                churn = [{'k': n} for n in range(64)]
                del churn[::2]
                self.assertEqual(_stream(bench.canonical_ir_sha256, ir), (stream, digest))
                gc.collect()
                self.assertEqual(bench.canonical_ir_sha256(ir), digest)
                for table in tables[:20] + tables[-1:]:
                    for name, value in (('key', ('main', 'renamed')), ('values', (7, 7)), ('symbol', 'other'),
                                        ('name', 'other'), ('ty', table.ty.elem)):
                        old = getattr(table, name)
                        setattr(table, name, value)
                        try:
                            self.assert_same_stream(ir)
                            self.assertNotEqual(bench.canonical_ir_sha256(ir), digest, (table.name, name))
                        finally:
                            setattr(table, name, old)
                    self.assertEqual(bench.canonical_ir_sha256(ir), digest)

    def test_static_table_aliases_and_order_are_kept_across_tables(self):
        from crank_lang.frontend.frontend import Node, StaticTable, Token
        first, second = self.tables(2)
        twin = StaticTable(first.name, first.ty, first.values, key=first.key)  # Equal fields, another object.
        self.assertEqual(twin.symbol, first.symbol)
        token = Token('name', 't0', 0, 2, 1, 1)
        uses = [Node('static_table', token, table.name, [], {'static_table': table}) for table in (first, second, first)]
        graphs = {
            'shared': _program(statics=[first, second], functions={'f': [first, second, first, second]}),
            'twin': _program(statics=[first, second], functions={'f': [twin, second, first, second]}),
            'swapped uses': _program(statics=[first, second], functions={'f': [second, first, first, second]}),
            'swapped tables': _program(statics=[second, first], functions={'f': [first, second, first, second]}),
            'through nodes': _program(statics=[first, second], functions={'f': uses}),
            'uses before tables': _program(functions={'f': uses, 'tables': [first, second]}),
            'in tuples and keys': _program(statics=[(first, second), {'a': first, 'b': second}, (first,)]),
            'nested': _program(statics=[StaticTable('outer', first.ty, (first, second)), second, first]),
        }
        digests = {}
        for label, ir in graphs.items():
            with self.subTest(graph=label):
                self.assert_same_stream(ir, label)
                digests[label] = bench.canonical_ir_sha256(ir)
        self.assertEqual(len(set(digests.values())), len(digests))
        frames = _frames(_stream(bench.canonical_ir_sha256, graphs['shared'])[0])
        self.assertEqual(frames.count('StaticTable'), 2)  # Each table's fields are written once,
        self.assertEqual(frames.count('ref'), 4)          # and every later use is a reference to its record.
        records = [frames[at + 1] for at, frame in enumerate(frames) if frame == 'StaticTable']
        self.assertEqual([frames[at + 1] for at, frame in enumerate(frames) if frame == 'ref'], records * 2)
        frames = _frames(_stream(bench.canonical_ir_sha256, graphs['twin'])[0])
        self.assertEqual((frames.count('StaticTable'), frames.count('ref')), (3, 3))

    def test_checked_program_with_several_constant_tables_hashes_the_same_bytes(self):
        from tools.checks.conformance import checked
        constants = {'PRIMES': '2, 3, 5, 7', 'EVENS': '2, 4, 6, 8', 'ODDS': '1, 3, 5, 7'}

        def compiled(values):
            entry = Path(directory) / 'main.crk'  # One path: tokens carry it into the fingerprint.
            entry.write_text(
                ''.join('const %s: [4]i32 = [4]i32 { %s }\n' % item for item in values.items())
                + 'fn pick(n: usize)->i32 { return PRIMES[n] + EVENS[n] + ODDS[n] }\n'
                'fn main()->i32 { return pick(1) }\n', encoding='utf-8')
            return checked(entry)

        with tempfile.TemporaryDirectory() as directory:
            self.check_several_constant_tables(compiled, constants)

    def check_several_constant_tables(self, compiled, constants):
        ir = compiled(constants)
        self.assertEqual(self.static_tables(ir), 3)
        self.assert_same_stream(ir)
        digest = bench.canonical_ir_sha256(ir)
        self.assertEqual(bench.canonical_ir_sha256(compiled(constants)), digest)
        self.assertEqual(_frames(_stream(bench.canonical_ir_sha256, ir)[0]).count('StaticTable'), 3)
        for name in constants:
            with self.subTest(changed=name):
                changed = compiled(dict(constants, **{name: '9, 9, 9, 9'}))
                self.assert_same_stream(changed)
                self.assertNotEqual(bench.canonical_ir_sha256(changed), digest)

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

    def repeated_leaves(self):
        from crank_lang.frontend.frontend import Node, Token, Ty
        from crank_lang.semantics.affine import Affine
        token = Token('name', 'x', 0, 1, 1, 1)
        shared = Ty('array', elem=Ty('i32'), size=Affine(2, (('n', 3),)), args=(Ty('u8'),))
        equal = Ty('array', elem=Ty('i32'), size=Affine(2, (('n', 3),)), args=(Ty('u8'),))
        other = Ty('array', elem=Ty('i64'), size=Affine(2, (('n', 3),)), args=(Ty('u8'),))
        affine = Affine(-1, (('a', 1), ('b', -2)))
        pair = (shared, 'caf\u00e9', 1.5)
        mixed = (shared, [token])  # Not a leaf: numbered once, then written as a reference.
        members = frozenset({'x', 2, None})
        leaves = [shared, equal, other, shared.elem, affine, pair, mixed, members, None, True, False,
                  1, 1.0, 0.0, -0.0, 0, b'\x00\xff', '1', (), (1,), (True,), (1.0,)]
        nodes = [Node('name', token, 'x', [], {'ty': leaf, 'again': leaf, 'kinds': [leaf, shared, pair]})
                 for leaf in leaves * 3]
        return shared, _program(functions={'f': nodes, 'direct': leaves + leaves, 'keys': {pair: shared, (): pair}},
                                future=[{members, pair, ()}, (pair, pair), [mixed, mixed]])

    def test_repeated_immutable_leaves_hash_the_same_bytes_under_every_cache_bound(self):
        shared, ir = self.repeated_leaves()
        expected, expected_digest = _stream(reference_canonical_ir_sha256, ir)
        for batch, cache in ((1, 0), (1, 1), (3, 2), (7, 5), (4096, 1 << 16)):
            with self.subTest(batch=batch, cache=cache), \
                    patch.object(bench, '_CANONICAL_FRAME_BATCH', batch), \
                    patch.object(bench, '_CANONICAL_FRAME_CACHE', cache):
                self.assertEqual(_stream(bench.canonical_ir_sha256, ir), (expected, expected_digest))
        # No frame outlives a call: a leaf changed between calls is read again.
        self.assertEqual(bench.canonical_ir_sha256(ir), expected_digest)
        object.__setattr__(shared, 'name', 'slice')
        self.assert_same_stream(ir)
        self.assertNotEqual(bench.canonical_ir_sha256(ir), expected_digest)
        object.__setattr__(shared, 'name', 'array')
        self.assertEqual(bench.canonical_ir_sha256(ir), expected_digest)
        object.__setattr__(shared, 'size', [1])
        outcome = _outcome(reference_canonical_ir_sha256, ir)
        self.assertEqual(outcome[0], 'TypeError')
        self.assertEqual(_outcome(bench.canonical_ir_sha256, ir), outcome)

    def test_a_repeated_immutable_leaf_is_encoded_once(self):
        from crank_lang.frontend.frontend import Node, Token, Ty
        token = Token('name', 'x', 0, 1, 1, 1)

        def encodings(ir):
            real = json.dumps
            with patch.object(json, 'dumps', side_effect=real) as dumps:
                digest = bench.canonical_ir_sha256(ir)
            return dumps.call_count, digest

        counts = {}
        for uses in (1, 50, 400):
            shared, pair = Ty('array', elem=Ty('i32'), size=4), (1, 'a', 2.5)
            ir = _program(functions={'f': [Node('name', token, 'x', [], {'ty': shared, 'span': pair, 'none': None,
                                                                         'flag': True}) for _ in range(uses)]})
            counts[uses], digest = encodings(ir)
            self.assertEqual(digest, reference_canonical_ir_sha256(ir))
        # The type, the tuple, None and True are encoded once however often they are used.
        self.assertEqual(counts[50], counts[1])
        self.assertEqual(counts[400], counts[1])
        self.assertGreaterEqual(counts[1], 4)

        # Equal leaves that are different objects are each read: nothing is assumed from equality.
        def distinct(uses):
            return _program(functions={'f': [Node('name', token, 'x', [], {'ty': Ty('array', elem=Ty('i32'), size=4)})
                                             for _ in range(uses)]})
        one, many = distinct(1), distinct(50)
        self.assertEqual(encodings(many)[0] - encodings(one)[0], 49)
        self.assertEqual(encodings(many)[1], reference_canonical_ir_sha256(many))
        # Without the cache every visit encodes, and the digest is the same.
        shared = Ty('i32')
        repeated = _program(functions={'f': [shared] * 50})
        cached = encodings(repeated)
        with patch.object(bench, '_CANONICAL_FRAME_CACHE', 0):
            uncached = encodings(repeated)
        self.assertGreaterEqual(uncached[0] - cached[0], 49)
        self.assertEqual(uncached[1], cached[1])
        self.assertEqual(cached[1], reference_canonical_ir_sha256(repeated))


if __name__ == '__main__':
    unittest.main()
