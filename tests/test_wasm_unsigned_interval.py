"""The unsigned interval emitted for log_summary.entry.digit."""
from types import SimpleNamespace
import unittest

from crank_lang.backends.direct_wasm import wasm_numeric
from crank_lang.backends.direct_wasm.direct_wasm import FunctionEmitter, _rewritten
from crank_lang.backends.direct_wasm.wasm_tidy import tidy
from crank_lang.backends.shared.wasm_binary import OP, call, const, local_get, local_tee, memory_op


def interval(low=48, high=57, *, first=local_get(0), second=local_get(0), ty="u8"):
    emitter = SimpleNamespace(backend=SimpleNamespace(audit_ir=False))
    left = first + const(low, "i32") + wasm_numeric.comparison(">=", ty).stack_ops
    right = second + const(high, "i32") + wasm_numeric.comparison("<=", ty).stack_ops
    return FunctionEmitter.boolean_branch(emitter, SimpleNamespace(value="and"), left, right)


def clean(code):
    return tidy(code, 2, 1, (), lambda index: (0, 1))[0]


class UnsignedIntervalTests(unittest.TestCase):
    def test_digit_uses_one_comparison_and_no_branch(self):
        emitted = interval()
        rewritten, cells = _rewritten(emitted, 2, lambda index: (0, 1))
        self.assertFalse(cells)
        result = clean(rewritten)
        self.assertEqual(result, local_get(0) + const(48, "i32") + OP["i32.sub"]
                         + const(9, "i32") + OP["i32.le_u"])
        self.assertLess(len(result), len(emitted))
        for value in (*range(256), 1 << 31, 0xffffffff):
            self.assertEqual(48 <= value <= 57, ((value - 48) & 0xffffffff) <= 9)

    def test_inlined_argument_is_evaluated_once_and_tee_kept_when_read(self):
        prefix = call(0) + local_tee(0)
        code = interval(100, 120, first=prefix) + local_get(0) + OP["i32.add"]
        self.assertEqual(clean(code), prefix + const(100, "i32") + OP["i32.sub"]
                         + const(20, "i32") + OP["i32.le_u"] + local_get(0) + OP["i32.add"])

    def test_near_misses_keep_the_branch(self):
        for code in (interval(57, 48), interval(ty="i32"), interval(second=local_get(1)),
                     interval(second=call(0)), interval(second=local_get(0) + memory_op("i32.load8_u")),
                     interval().replace(OP["else"] + const(0, "i32"), OP["else"] + const(1, "i32"))):
            with self.subTest(code=code):
                self.assertEqual(clean(code), code)
