"""Direct Wasm instruction passes: the skip tests and the kept decodings change no byte of any pass."""
import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from crank_lang.backends.direct_wasm import direct_wasm, wasm_bulk, wasm_code
from crank_lang.backends.shared.wasm_binary import LINE_MARK, LOCATION_MARK_BIT, const
from crank_lang.backends.direct_wasm.wasm_code import (
    _decode, decode, drop_masked_range_checks, flatten_or, fold_offsets, mask_tests, tee_pairs, thread_width_chains)

ROOT = Path(__file__).resolve().parent.parent
GET, SET, TEE, DROP = 0x20, 0x21, 0x22, b"\x1a"
GUARDS = {"_OR_SHAPE": b"", "_EQ_THEN_OR": b"", "_MASKED_SET": (b"", b""),
          "_WIDTH_ARM": b"", "_WIDTH_END": b"", "_WIDTH_STARTS": (b"", b"")}
PASSES = (flatten_or, mask_tests, drop_masked_range_checks, thread_width_chains)


def unguarded():
    """The passes as they were: every skip test passes and no decoding is kept."""
    stack = contextlib.ExitStack()
    for name, value in GUARDS.items():
        stack.enter_context(mock.patch.object(wasm_code, name, value))
    for module in (wasm_code, wasm_bulk):
        stack.enter_context(mock.patch.object(module, "_remember", lambda code, instructions: None))
    return stack


def equal(local, value):
    return bytes([GET, local, 0x41, value, 0x46])


def width_chain(kind, result, first, local, arms, tail):
    """block kind; (first|local.get local; i32.const K; i32.lt_u; if; arm; br 1; end)*; tail; br 0; end; local.set result"""
    code = bytes([0x02, kind])
    for position, (limit, arm) in enumerate(arms):
        code += (first if position == 0 else bytes([GET, local])) + bytes([0x41, limit, 0x49, 0x04, 0x40]) + arm
        code += b"\x0c\x01\x0b"
    return code + tail + b"\x0c\x00\x0b" + bytes([SET, result])


CHANGED = {
    flatten_or: equal(0, 32) + b"\x04\x7f\x41\x01\x05" + equal(0, 10) + b"\x0b",
    mask_tests: equal(0, 32) + equal(0, 10) + b"\x72" + equal(0, 9) + b"\x72",
    drop_masked_range_checks: bytes([GET, 0, 0x41, 30, 0x71, SET, 1, GET, 1, 0x41, 32, 0x4f, 0x04, 0x40, 0x00, 0x0b,
                                     GET, 1, SET, 2]),
    thread_width_chains: (
        width_chain(0x7f, 2, bytes([GET, 0]), 0, [(0x10, b"\x41\x01"), (0x20, b"\x41\x02")], b"\x41\x03")
        + width_chain(0x7e, 3, bytes([GET, 0, TEE, 1]), 1, [(0x10, b"\x42\x01"), (0x20, b"\x42\x02")], b"\x42\x03")),
}


class SkipTests(unittest.TestCase):
    def test_each_pass_still_rewrites_its_shape(self):
        for rewrite, code in CHANGED.items():
            with self.subTest(rewrite.__name__):
                wasm_code._DECODED.clear()
                result = rewrite(code)
                self.assertNotEqual(result, code)
                with unguarded():
                    wasm_code._DECODED.clear()
                    self.assertEqual(rewrite(code), result)

    def test_shape_in_immediate_bytes_changes_nothing(self):
        # The guard bytes inside an f64 constant are no instructions: the pass still decodes and declines.
        for rewrite, guard in ((flatten_or, wasm_code._OR_SHAPE), (mask_tests, wasm_code._EQ_THEN_OR),
                               (drop_masked_range_checks, wasm_code._MASKED_SET[1]),
                               (thread_width_chains, wasm_code._WIDTH_ARM)):
            code = b"\x44" + guard.ljust(8, b"\x00") + DROP
            with self.subTest(rewrite.__name__):
                self.assertEqual(rewrite(code), code)

    def test_unsupported_code_is_returned_as_given(self):
        code = b"\xfd\x0c" + bytes(16) + DROP + b"".join(CHANGED.values())
        for rewrite in PASSES + (tee_pairs, fold_offsets):
            with self.subTest(rewrite.__name__):
                self.assertEqual(rewrite(code), code)


class KeptDecodings(unittest.TestCase):
    def kept(self, rewrite, code):
        wasm_code._DECODED.clear()
        result = rewrite(code)
        self.assertNotEqual(result, code)
        self.assertIn(result, wasm_code._DECODED)
        self.assertEqual(decode(result), _decode(result))
        with unguarded():
            wasm_code._DECODED.clear()
            self.assertEqual(rewrite(code), result)
        return result

    def test_folded_offsets(self):
        # local.get 0; i32.const 8; i32.add; i32.load; local.get 1; i32.const 300; i32.add; local.get 2; i64.store
        code = (bytes([GET, 0, 0x41, 8, 0x6a, 0x28, 2, 0]) + bytes([GET, 1, 0x41, 0xac, 0x02, 0x6a, GET, 2, 0x37, 3, 4]))
        self.assertEqual(self.kept(fold_offsets, code),
                         bytes([GET, 0, 0x28, 2, 8, GET, 1, GET, 2, 0x37, 3, 0xb0, 0x02]))

    def test_tee_pairs(self):
        wide = bytes([SET, 0x80, 0x01, GET, 0x80, 0x01])
        code = bytes([GET, 0, SET, 1, GET, 1, SET, 2, GET, 3]) + wide + DROP
        self.assertEqual(self.kept(tee_pairs, code), bytes([GET, 0, TEE, 1, SET, 2, GET, 3, TEE, 0x80, 0x01]) + DROP)

    def test_tee_pairs_across_marks(self):
        line = const(LINE_MARK | 7, "i64") + DROP
        location = const(LINE_MARK | LOCATION_MARK_BIT | 9, "i64") + DROP
        code = bytes([GET, 0, SET, 1]) + line + location + line + bytes([GET, 1]) + DROP
        self.assertEqual(self.kept(tee_pairs, code), bytes([GET, 0]) + line + line + bytes([TEE, 1]) + location + DROP)

    def test_unchanged_code_keeps_nothing(self):
        code = bytes([GET, 0, GET, 1, 0x6a, SET, 2])
        for rewrite in (fold_offsets, tee_pairs):
            wasm_code._DECODED.clear()
            self.assertEqual(rewrite(code), code)
            self.assertEqual(list(wasm_code._DECODED), [code])

    def test_kept_decodings_stay_bounded(self):
        wasm_code._DECODED.clear()
        for local in range(40):
            tee_pairs(bytes([GET, local, SET, 0x7f, GET, 0x7f]))
        self.assertLessEqual(len(wasm_code._DECODED), 8)


class WholeProgram(unittest.TestCase):
    def test_every_function_body_matches_the_unguarded_passes(self):
        real, bodies, changed = direct_wasm._rewritten, [], {}

        def both(code, local_count, function_arity, debug_frames=(), *, verify=None, repeated=None):
            with unguarded():
                wasm_code._DECODED.clear()
                expected = real(code, local_count, function_arity, debug_frames, repeated=repeated)
                for rewrite in PASSES + (fold_offsets, tee_pairs):
                    changed[rewrite.__name__] = changed.get(rewrite.__name__, 0) + (rewrite(code) != code)
            wasm_code._DECODED.clear()
            result = real(code, local_count, function_arity, debug_frames, verify=verify, repeated=repeated)
            self.assertEqual(result, expected)
            for stage in (result[0], fold_offsets(code), tee_pairs(code)):
                self.assertEqual(decode(stage), _decode(stage))
            bodies.append(code)
            return result

        source = ROOT / "applications" / "config_check" / "main.crk"
        # Audit all emitted bodies, including those inlined away before serialization.
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(direct_wasm, "_rewritten", both), \
                mock.patch.object(sys, "argv", ["crank", "build", str(source), "--target", "wasm", "--wasm-backend",
                                                "direct", "--verify-ir", "-o", folder]), \
                contextlib.redirect_stdout(io.StringIO()):
            import crank
            self.assertEqual(crank.main(), 0)
            self.assertTrue((Path(folder) / "module.wasm").stat().st_size)
        self.assertGreater(len(bodies), 50)
        # The program reaches both kept decodings and a guarded rewrite, here on each body as emitted.
        self.assertTrue(changed["fold_offsets"] and changed["tee_pairs"] and changed["flatten_or"], changed)


if __name__ == "__main__":
    unittest.main()
