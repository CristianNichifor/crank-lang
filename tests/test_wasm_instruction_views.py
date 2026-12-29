"""Direct Wasm read-only passes can share decoded instructions across rewrites."""
import unittest
from unittest import mock

from crank_lang.backends.direct_wasm import wasm_code as wasm


class InstructionViews(unittest.TestCase):
    def setUp(self):
        wasm._DECODED.clear()
        self.addCleanup(wasm._DECODED.clear)

    def test_only_mutating_clients_need_private_lists(self):
        code = b'\x20\x00\x21\x01\x20\x01\x1a'
        view = wasm._instructions(code)
        self.assertIsInstance(view, tuple)
        copy = wasm.decode(code)
        copy.clear()
        self.assertIs(wasm._instructions(bytearray(code)), view)
        self.assertEqual(list(view), wasm._decode(code))
        with mock.patch.object(wasm, 'decode', side_effect=AssertionError('unexpected copy')):
            self.assertEqual(wasm.tee_pairs(code), b'\x20\x00\x22\x01\x1a')
        self.assertEqual(wasm.decode(code), wasm._decode(code))

    def test_missing_opcodes_skip_scans_and_immediate_hits_do_not_rewrite(self):
        for rewrite in (wasm.fold_offsets, wasm.forward_loads, wasm.tee_pairs):
            with self.subTest(rewrite=rewrite.__name__):
                empty = b'\x41\x00\x1a'
                with mock.patch.object(wasm, '_instructions', side_effect=AssertionError('unexpected decode')):
                    self.assertIs(rewrite(empty), empty)
                # All required opcodes occur in the bits of a single f64.
                literal = b'\x44\x20\x01\x21\x01\x20\x01\x28\x6a\x1a'
                self.assertIs(rewrite(literal), literal)
                vector = literal + b'\xfd\x0c' + bytes(16)
                self.assertIs(rewrite(vector), vector)

    def test_forwarded_loads_retain_targets_and_hand_off_exact_rows(self):
        # A store of local 128 followed by two loads, one copied through
        # local 3. Leave the local.set for the next pass to merge.
        store = b'\x20\x00\x20\x80\x01\x36\x02\x00'
        load = b'\x20\x00\x28\x02\x00'
        via = b'\x21\x03\x20\x03\x1a'
        code = store + load + via + load + b'\x1a'
        expected = store + b'\x20\x80\x01' + via + b'\x20\x80\x01\x1a'
        with mock.patch.object(wasm, '_decode', wraps=wasm._decode) as decoded:
            forwarded = wasm.forward_loads(code)
            self.assertEqual(forwarded, expected)
            result = wasm.tee_pairs(forwarded)
            self.assertEqual(result, expected.replace(via, b'\x22\x03\x1a'))
            self.assertEqual(decoded.call_count, 1)
        for stage in (code, forwarded, result):
            self.assertEqual(wasm.decode(stage), wasm._decode(stage))
