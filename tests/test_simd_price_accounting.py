"""One guest execution should reconcile with isolated per-opcode replay."""
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.direct_wasm.wasm_binary import Module, OP, const, memory_fill
from tools.profiling import wasm_instruction_profile as profile
from tools.profiling.simd_pricing_probe import accounting, audit, dynamic, run

simd = dynamic.simd
VECTOR = simd(0x0c) + bytes(16)
UNARY = (0xe0, 0xe3, 0xec, 0xef)
BINARY = (0x71, 0x91, 0xb1, 0xd1, 0x95, 0x9e, 0x9f,
          0xe4, 0xe5, 0xe6, 0xe8, 0xe9, 0xea, 0xf0, 0xf1, 0xf2, 0xf4, 0xf5, 0xf6)


def packed_main():
    module = Module()
    module.uses_simd128 = True
    module.declare_memory(1, 1, export="memory")
    main = module.declare_function((), "i32", export="uni_run")
    body = b"".join(VECTOR + simd(op) + OP["drop"] for op in UNARY)
    body += b"".join(VECTOR * 2 + simd(op) + OP["drop"] for op in BINARY)
    body += const(14, "i32") + const(2, "i32") + OP["i32.div_u"] + OP["drop"]
    body += const(0, "i32") * 2 + const(5, "i32") + memory_fill()
    module.define_function(main, (), body + const(0, "i32"))
    return module.encode()


class ReviewPriceTests(unittest.TestCase):
    def test_exact_candidates_and_policy_drift(self):
        actual = run.candidate_prices()
        self.assertEqual(accounting.review_prices(), actual)
        extension = accounting.review_prices(packed=True)
        self.assertEqual(extension.keys() - actual.keys(), set(UNARY + BINARY))
        for op, price in ((0xe3, 24), (0xef, 16), (0xe7, 24), (0xf3, 16)):
            self.assertEqual(extension[op][2], price)
        swapped = {**actual, 0x41: actual[0x42], 0x42: actual[0x41]}
        with patch.object(accounting, "candidate_prices", return_value=swapped):
            for packed in (False, True):
                with self.assertRaisesRegex(ValueError, "policy disagrees"):
                    accounting.review_prices(packed=packed)

    def test_unreachable_and_unsupported_still_rejected(self):
        review = dynamic.candidate_profiler(accounting.review_prices(packed=True))
        for op, reason in ((0x4d, "Unpriced"), (0x100, "Unsupported"), (0xe2, "Unsupported")):
            with self.assertRaisesRegex(ValueError, reason):
                review.instrument(audit._isolated(simd(op)))
        with self.assertRaisesRegex(ValueError, "Unpriced"):
            dynamic.candidate_profiler(accounting.review_prices()).instrument(packed_main())

    @unittest.skipUnless(shutil.which("llvm-objdump") and shutil.which("node"), "needs LLVM and Node")
    def test_packed_opcode_boundaries_and_hosted_accounting(self):
        binary = packed_main()
        prices = accounting.review_prices(packed=True)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "packed.wasm"
            path.write_bytes(binary)
            report = run.inventory(path, True, prices, by_index=True)
            self.assertEqual(report["distinct_opcodes"], 24)
        audit.check_candidates(prices, dynamic.candidate_profiler(prices))
        row = accounting.account(binary, packed=True)
        self.assertEqual(row["status"], 0)
        self.assertEqual((row["simd_raw"], row["simd_weighted"]), (65, 103))
        self.assertEqual(row["scalar_extra"], 11)
        self.assertEqual(row["fill_bytes"], 5)
        self.assertEqual(row["executed_cost"], row["instructions"] + 49 + 5 / 8)
        self.assertEqual(row["operations"]["0x0c v128.const"]["count"], 42)
        self.assertFalse(row["production"])
        with self.assertRaisesRegex(ValueError, "Unpriced SIMD"):
            profile.instrument(binary)

    @unittest.skipUnless(shutil.which("node"), "needs Node")
    def test_path_sensitive_counts_and_scalar_defaults(self):
        original = profile.OP_WEIGHTS.copy()
        for rounds in (0, 1, 3):
            row = accounting.account(dynamic.division_module(), symbol="verify", rounds=rounds)
            for name, count in (("0xe7 f32x4.div", (rounds + 1) // 2), ("0xf3 f64x2.div", rounds // 2)):
                self.assertEqual(row["operations"].get(name, {}).get("count", 0), count)
        row = accounting.account(dynamic.loop_module(), symbol="verify", rounds=257)
        self.assertEqual(len(row["operations"]), 51)
        self.assertEqual(row["simd_raw"], 110 * 257)
        self.assertEqual(row["simd_weighted"], 148 * 257)
        scalar = dynamic._countdown(b"")
        row = accounting.account(scalar, symbol="verify", rounds=1)
        self.assertEqual(row["operations"], {})
        self.assertEqual(profile.instrument(scalar), dynamic.candidate_profiler(accounting.review_prices()).instrument(scalar))
        self.assertEqual(profile.OP_WEIGHTS, original)
