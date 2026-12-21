"""One guest execution should reconcile with isolated per-opcode replay."""
import json
from pathlib import Path
import subprocess
import sys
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
            profile.instrument(binary, simd_model=None)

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


class VersionedPriceTests(unittest.TestCase):
    def test_exact_v1_prices_and_scalar_isolation(self):
        independent = accounting.review_prices(packed=True)
        self.assertEqual(profile.SIMD_MODEL, "simd-v1")
        self.assertEqual(profile.SIMD_WEIGHTS, {op: row[2] for op, row in independent.items()})
        before = profile.OP_WEIGHTS.copy()
        with self.assertRaisesRegex(ValueError, "Unknown SIMD cost model"):
            profile.instrument(packed_main(), simd_model="unknown")
        profile.instrument(packed_main(), simd_model="simd-v1")
        self.assertEqual(profile.OP_WEIGHTS, before)
        with self.assertRaisesRegex(ValueError, "Unpriced SIMD"):
            profile.instrument(packed_main(), simd_model=None)
        scalar = dynamic._countdown(b"")
        self.assertEqual(profile.instrument(scalar), profile.instrument(scalar, simd_model="simd-v1"))

    @unittest.skipUnless(shutil.which("node"), "needs Node")
    def test_per_round_model_is_not_interchangeable(self):
        binary = dynamic._countdown(b"")
        low, high = profile.run(binary, "verify", [0, 3])
        first, second = profile.run(binary, "verify", [0, 3], simd_model="simd-v1")
        self.assertEqual(low["simd_model"], "simd-v2")
        self.assertEqual(profile.per_iteration(low, high), profile.per_iteration(first, second))
        with self.assertRaisesRegex(ValueError, "different SIMD cost models"):
            profile.per_iteration(low, second)

    @unittest.skipUnless(shutil.which("node"), "needs Node")
    def test_profile_cli_and_count_agree_with_independent_review(self):
        with tempfile.TemporaryDirectory() as folder:
            module = Path(folder) / "module.wasm"

            def cli(*options):
                command = [sys.executable, profile.__file__, str(module), "--json", *options]
                return json.loads(subprocess.check_output(command, timeout=60))["module"]

            module.write_bytes(dynamic.loop_module())
            row = cli("--simd-model", "simd-v1", "--rounds", "0", "257")
            self.assertEqual(row["simd_model"], "simd-v1")
            self.assertEqual(row["values"], ["0", "257"])
            self.assertEqual(row["totals"]["total"], 189)
            self.assertEqual(row["totals"]["op_weight"], 38)
            module.write_bytes(packed_main())
            whole = cli("--main")
            counted = profile.count(folder)
            review = accounting.account(module.read_bytes(), packed=True)
            self.assertEqual(whole["simd_model"], "simd-v2")
            self.assertEqual(counted["simd_model"], "simd-v2")
            for key in ("status", "consumed", "instructions", "op_weight", "copy_bytes", "fill_bytes"):
                self.assertEqual(whole[key], counted[key])
                self.assertEqual(whole[key], review[key])


class ProductionPriceTests(unittest.TestCase):
    # Opcode groups are specified by operand count and profile class.
    COMPARISONS = (0x25, 0x26, 0x29, 0x2a, 0x2f, 0x30, 0x33, 0x34,
                   0x39, 0x3a, 0x3d, 0x3e, 0xd8, 0xda, 0x43, 0x45, 0x49, 0x4b)
    BITMASKS = (0x64, 0x84, 0xa4, 0xc4)
    SATURATING = (0x6f, 0x70, 0x72, 0x73, 0x8f, 0x90, 0x92, 0x93)
    BINARY_BITS = (0x4e, 0x50, 0x51)

    def test_exact_v2_extension_and_dead_code_rejection(self):
        extension = self.COMPARISONS + self.BITMASKS + self.BINARY_BITS + self.SATURATING + (0x52,)
        v1 = {op: row[2] for op, row in accounting.review_prices(packed=True).items()}
        self.assertEqual(profile.SIMD_V2_WEIGHTS, {**v1, **dict.fromkeys(extension, 1)})
        for op in extension:
            binary = audit._isolated(simd(op))
            profile.instrument(binary)
            with self.assertRaisesRegex(ValueError, f"Unpriced SIMD instruction 0xfd {op:#x}"):
                profile.instrument(binary, simd_model="simd-v1")
        for op, reason in ((0x4d, "Unpriced"), (0x100, "Unsupported"), (0xe2, "Unsupported")):
            with self.assertRaisesRegex(ValueError, reason):
                profile.instrument(audit._isolated(simd(op)))

    @unittest.skipUnless(shutil.which("node"), "needs Node")
    def test_repeated_v2_execution_matches_independent_counts(self):
        groups = ((self.COMPARISONS, 2), (self.BITMASKS, 1),
                  (self.BINARY_BITS, 2), (self.SATURATING, 2), ((0x52,), 3), ((0xe3,), 1))
        payload = b"".join(VECTOR * operands + simd(op) + OP["drop"]
                           for ops, operands in groups for op in ops)
        rounds = [0, 3, 257]
        baseline = profile.run(dynamic._countdown(b""), "verify", rounds)
        records = profile.run(dynamic._countdown(payload), "verify", rounds)
        for n, scalar, packed in zip(rounds, baseline, records, strict=True):
            self.assertEqual(packed["simd_model"], "simd-v2")
            self.assertEqual(packed["value"], "0")
            before = profile.totals(profile.whole_run(scalar))
            after = profile.totals(profile.whole_run(packed))
            for key, units in {"total": 136, "const": 66, "compare": 18,
                               "other": 39, "arithmetic": 13, "op_weight": 23}.items():
                self.assertEqual(after[key] - before[key], units * n, key)
            counts = {op: count for row in packed["functions"].values()
                      for op, count in row.get("simd", {}).items()}
            self.assertEqual(counts, {0x0c: 66 * n,
                                     **{op: n for ops, _ in groups for op in ops}} if n else {})
