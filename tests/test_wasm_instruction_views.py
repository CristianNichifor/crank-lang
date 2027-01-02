"""Direct Wasm read-only passes can share decoded instructions across rewrites."""
import unittest
from unittest import mock

from crank_lang.backends.direct_wasm import wasm_cells, wasm_code as wasm, wasm_temps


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

    def test_unsupported_body_reuses_only_the_scalar_rejection(self):
        prefix = b'\x20\x00\x1a' * 64
        for extension in (b'\xfd\x0c' + bytes(16), b'\xfe\x10\x02\x00'):
            code = prefix + extension + b'\x10\x01'
            with self.subTest(extension=extension), mock.patch.object(wasm, '_decode', wraps=wasm._decode) as walk:
                for data in (code, bytearray(code)):
                    with self.assertRaisesRegex(wasm.Unsupported, f'Unsupported Wasm opcode 0x{extension[0]:02x}'):
                        wasm.decode(data)
                walk.assert_called_once_with(code)
                rows = wasm.decode_structure(code)
                self.assertEqual(rows[-1], [wasm.CALL, 1, b'\x10\x01'])
                rows.clear()
                self.assertEqual(wasm.decode_structure(code), wasm._decode(code, structural=True))
                with self.assertRaises(wasm.Unsupported):
                    wasm.decode(code)

    def test_bad_structure_keeps_its_own_error_and_cache_stays_bounded(self):
        for byte in range(10):
            code = bytes((0x41, byte, 0xfd, 0x0c))
            for _ in range(2):
                with self.assertRaisesRegex(wasm.Unsupported, 'Truncated SIMD constant'):
                    wasm.decode_structure(code)
                with self.assertRaisesRegex(wasm.Unsupported, 'Unsupported Wasm opcode 0xfd'):
                    wasm.decode(code)
        self.assertLessEqual(len(wasm._DECODED), 8)

    def test_structural_views_share_only_scalar_rows(self):
        body = bytearray(b'\x20\x00\x1a')
        view = wasm._instructions(body)
        self.assertIs(wasm._structure(body), view)
        wasm.decode_structure(body).clear()
        body[1] = 3
        self.assertEqual(wasm._structure(body)[0][1], 3)
        self.assertEqual(view[0][1], 0)

    def test_local_copy_reuses_the_original_read_row(self):
        # A noncanonical encoding of local 128 must survive substitution.
        source = b'\x20\x80\x81\x00'
        read = b'\x20\x02'
        body = source + b'\x21\x02' + read + read + b'\x6a'
        rows = wasm._instructions(body)
        with mock.patch.object(wasm, '_leb', side_effect=AssertionError('redecoded local')):
            result = wasm.remove_local_copies(body)
            self.assertEqual(result, source * 2 + b'\x6a')
            for item in wasm._instructions(result)[:2]:
                self.assertIs(item, rows[0])
        self.assertEqual(wasm.decode(result), wasm._decode(result))

    def test_local_copy_without_candidates_needs_no_read_count_pass(self):
        class Rows(tuple):
            def __iter__(self):
                raise AssertionError('unexpected full read-count walk')

        body = (b'\x20\x00\x41\x01\x6a\x21\x01' * 24)
        with mock.patch.object(wasm, '_instructions', return_value=Rows(wasm._decode(body))):
            self.assertIs(wasm.remove_local_copies(body), body)
        with mock.patch.object(wasm, '_instructions', side_effect=AssertionError('unexpected decode')):
            for fragment in (b'\x20\x00\x1a', b'\x41\x02\x21\x01', b'\x41\x01\x22\x02'):
                self.assertIs(wasm.remove_local_copies(fragment), fragment)

    def test_impossible_temporary_and_cell_rewrites_skip_decoding(self):
        body = b'\x41\x00\x1a'
        with mock.patch.object(wasm, '_decode', side_effect=AssertionError('unexpected decode')):
            self.assertIs(wasm_temps.forward_temporaries(body), body)
            self.assertIs(wasm_temps.join_temporaries(body), body)
            self.assertIs(wasm_temps.float_offsets(body), body)
            self.assertEqual(wasm_temps.narrow_extended_locals(body, 0, ('i64',)), (body, ('i64',)))
            self.assertEqual(wasm_cells.reuse_cells(body, 0), (body, ()))

    def test_opcode_bytes_inside_a_constant_do_not_change_it(self):
        body = b'\x44\x20\x21\x22\xac\xad\x6a\x11\x00\x1a'
        self.assertIs(wasm_temps.forward_temporaries(body), body)
        self.assertIs(wasm_temps.join_temporaries(body), body)
        self.assertIs(wasm_temps.float_offsets(body), body)
        self.assertEqual(wasm_temps.narrow_extended_locals(body, 0, ('i64',)), (body, ('i64',)))
        self.assertEqual(wasm_cells.reuse_cells(body, 0), (body, ()))
