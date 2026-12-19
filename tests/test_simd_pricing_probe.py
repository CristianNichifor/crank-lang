"""Review-only pricing checks, with no production weight changes."""
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from tools.profiling.simd_pricing_probe import dynamic, run as probe


class PricingProbeTests(unittest.TestCase):
    def prices(self, rows, header='subopcode\tmnemonic\tclass\tweight\n'):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'candidate.tsv'
            path.write_text(header + rows)
            return probe.candidate_prices(path)

    def test_candidate_policy_matches_existing_scalar_division_prices(self):
        production = probe.profile.OP_WEIGHTS.copy()
        prices = probe.candidate_prices()
        self.assertEqual(prices[0xe7], ('f32x4.div', 'arithmetic', 4 * production[0x95]))
        self.assertEqual(prices[0xf3], ('f64x2.div', 'arithmetic', 2 * production[0xa3]))
        self.assertTrue(all(weight == 1 for opcode, (_, _, weight) in prices.items()
                            if opcode not in probe.DIVISION_LANES))
        self.assertEqual(probe.profile.OP_WEIGHTS, production)
        self.assertFalse(any((0xfd, opcode) in production for opcode in prices))

    def test_candidate_loop_covers_every_price_without_modifying_production(self):
        prices = probe.candidate_prices()
        binary = dynamic.loop_module()
        (_, counts), = probe.body_counts(binary)
        self.assertEqual(len(prices), 51)
        self.assertEqual(counts, {op: 60 if op == 0x0c else 1 for op in prices})
        original = probe.profile.OP_WEIGHTS
        snapshot = original.copy()
        review = dynamic.candidate_profiler(prices)
        self.assertIsNot(review.OP_WEIGHTS, original)
        review.instrument(binary)
        with self.assertRaisesRegex(ValueError, 'Unpriced SIMD instruction'):
            probe.profile.instrument(binary)
        del prices[0x8e]
        with self.assertRaisesRegex(ValueError, 'Unpriced SIMD instruction 0xfd 0x8e'):
            dynamic.candidate_profiler(prices).instrument(binary)
        review.instrument(binary)
        self.assertIs(probe.profile.OP_WEIGHTS, original)
        self.assertEqual(original, snapshot)

    @unittest.skipUnless(shutil.which('node'), 'requires Node')
    def test_candidate_loop_executes_exact_counts_even_on_repeated_calls(self):
        snapshot = probe.profile.OP_WEIGHTS.copy()
        review = dynamic.candidate_profiler(probe.candidate_prices())
        binary = dynamic.loop_module()
        records = dynamic.measure(review, binary)
        self.assertEqual([(r['value'], r['raw'], r['weighted']) for r in records],
                         [(0, 6, 6), (1, 195, 233), (257, 48579, 58345), (1, 195, 233), (0, 6, 6)])
        review.OP_WEIGHTS[0xfd, 0xe7] = 1
        with self.assertRaisesRegex(ValueError, 'Unexpected candidate totals'):
            dynamic.measure(review, binary)
        self.assertEqual(probe.profile.OP_WEIGHTS, snapshot)
        with self.assertRaisesRegex(ValueError, 'Unpriced SIMD instruction'):
            probe.profile.instrument(binary)

    @unittest.skipUnless(shutil.which('node'), 'requires Node')
    def test_division_prices_follow_executed_branch(self):
        snapshot = probe.profile.OP_WEIGHTS.copy()
        review = dynamic.candidate_profiler(probe.candidate_prices())
        binary = dynamic.division_module()
        rows = dynamic.measure_divisions(review, binary)
        self.assertEqual([(r['value'], r['raw'], r['weighted']) for r in rows[:5]],
                         [(0, 6, 6), (7, 27, 50), (12, 49, 87), (19, 70, 131), (1543, 5531, 10418)])
        self.assertEqual(rows[5:], rows[:3][::-1])

        # Swapping the two prices preserves the total cost of the old loop.
        review.OP_WEIGHTS[0xfd, 0xe7], review.OP_WEIGHTS[0xfd, 0xf3] = 16, 24
        dynamic.measure(review, dynamic.loop_module())
        with self.assertRaisesRegex(ValueError, 'Division op_weight at rounds=1'):
            dynamic.measure_divisions(review, binary)
        self.assertEqual(probe.profile.OP_WEIGHTS, snapshot)
        with self.assertRaisesRegex(ValueError, 'Unpriced SIMD instruction'):
            probe.profile.instrument(binary)

    @unittest.skipUnless(shutil.which('node'), 'requires Node')
    def test_division_probe_checks_classes_even_when_costs_match(self):
        review = dynamic.candidate_profiler(probe.candidate_prices())
        classify = review._simd_class
        review._simd_class = lambda op: 'other' if op == 0xf3 else classify(op)
        with self.assertRaisesRegex(ValueError, 'Division arithmetic at rounds=2'):
            dynamic.measure_divisions(review, dynamic.division_module())

    @unittest.skipUnless(shutil.which('node'), 'requires Node')
    def test_candidate_counts_execute_real_direct_checksum(self):
        from crank_lang.backends.direct_wasm.direct_wasm import build
        from crank_lang.frontend.modules import compile_path

        _, checker, diagnostics, _ = compile_path(probe.ROOT / 'benchmarks/simd-checksum/narrow.crk')
        self.assertEqual(diagnostics, [])
        review = dynamic.candidate_profiler(probe.candidate_prices())
        with tempfile.TemporaryDirectory() as folder:
            build(checker, folder, experimental_simd=True)
            binary = (Path(folder) / 'module.wasm').read_bytes()
            rows = dynamic.measure(review, binary, checksum=True)
        self.assertEqual([r['value'] for r in rows], [1179648, 946804, 1107572, 946804, 1179648])
        self.assertEqual([r['raw'] for r in rows], [r['weighted'] for r in rows])
        self.assertGreater(rows[2]['raw'], rows[1]['raw'])
        with self.assertRaisesRegex(ValueError, 'Unpriced SIMD instruction'):
            probe.profile.instrument(binary)

    @unittest.skipUnless(shutil.which('node'), 'requires Node')
    def test_checksum_attribution_detects_missing_unit_price_opcode(self):
        from crank_lang.backends.direct_wasm.direct_wasm import build
        from crank_lang.frontend.modules import compile_path

        _, checker, diagnostics, _ = compile_path(probe.ROOT / 'benchmarks/simd-checksum/narrow.crk')
        self.assertEqual(diagnostics, [])
        with tempfile.TemporaryDirectory() as folder:
            build(checker, folder, experimental_simd=True)
            binary = (Path(folder) / 'module.wasm').read_bytes()
        prices = probe.candidate_prices()
        review = dynamic.candidate_profiler(prices)
        original = review.OP_WEIGHTS.copy()
        # Omit i16x8.add. Its unit price adds no surcharge to the baseline.
        partial = {'opcodes': ['0x00 v128.load', '0x0b v128.store', '0x10 i16x8.splat']}
        with self.assertRaisesRegex(ValueError, 'SIMD execution counts disagree'):
            dynamic.measure_checksum(review, binary, partial, prices)
        self.assertEqual(review.OP_WEIGHTS, original)
        with self.assertRaisesRegex(ValueError, 'Unpriced SIMD instruction'):
            probe.profile.instrument(binary)

    def test_direct_simd_debug_names_precede_llvm_target_features(self):
        from crank_lang.backends.direct_wasm.direct_wasm import build
        from crank_lang.frontend.modules import compile_path

        _, checker, diagnostics, _ = compile_path(probe.ROOT / 'benchmarks/simd-checksum/narrow.crk')
        self.assertEqual(diagnostics, [])
        with tempfile.TemporaryDirectory() as folder:
            build(checker, folder, trap_reports=True, line_table=True, experimental_simd=True)
            binary = (Path(folder) / 'module.wasm').read_bytes()
        custom = [probe.profile.Reader(data).name() for section, data in probe.profile.sections(binary)
                  if section == 0]
        self.assertIn('crank.lines', custom)
        self.assertLess(custom.index('name'), custom.index('target_features'))

    @unittest.skipUnless(all(shutil.which(tool) for tool in ('clang', 'wasm-ld', 'llvm-objdump', 'node')),
                         'requires Clang Wasm, LLVM and Node')
    def test_hosted_checksum_inventories_include_debug_and_release(self):
        prices = probe.candidate_prices()
        with tempfile.TemporaryDirectory() as folder:
            reports, counts = probe.hosted_checksums(Path(folder), prices, dynamic.candidate_profiler(prices))
        for mode in ('debug', 'release'):
            for variant in ('clang', 'direct', 'direct-vector'):
                name = f'hosted-{mode}-{variant}'
                with self.subTest(name=name):
                    self.assertEqual([row['value'] for row in counts[name]],
                                     [1179648, 946804, 1107572, 946804, 1179648])
                    report = reports[name]
                    if variant == 'direct-vector':
                        self.assertIn('0x8e i16x8.add', report['opcodes'])
                        self.assertIn('Unpriced SIMD instruction', report['enforcement'])
                        for row in counts[name]:
                            n = row['rounds']
                            # Two loads and a store per add. The initial splat
                            # and conversion to/from arrays are loop-invariant.
                            self.assertEqual(row['simd_executions'], {
                                '0x00 v128.load': 2 * n + 2, '0x0b v128.store': n + 3,
                                '0x10 i16x8.splat': 1, '0x8e i16x8.add': n,
                            })
                            self.assertEqual(row['simd_raw'], 4 * n + 6)
                            self.assertEqual(row['simd_weighted'], row['simd_raw'])
                    else:
                        self.assertEqual(report['static_occurrences'], 0)
                        for row in counts[name]:
                            self.assertEqual(row['simd_executions'], {})
                            self.assertEqual((row['simd_raw'], row['simd_weighted']), (0, 0))

    def test_llvm_counts_distinguish_unnamed_direct_functions(self):
        functions, names = probe.llvm_counts("""
00000004 <CODE>:
00000005 <>:
      06: fd 6e    i8x16.add
00000009 <wrapper>:
      0a: 0b       end
0000000c <>:
      0d: fd 8e 01 i16x8.add
""", by_index=True)
        self.assertEqual(functions, {'function_0': {0x6e: 1}, 'function_2': {0x8e: 1}})
        self.assertEqual(names, {0x6e: 'i8x16.add', 0x8e: 'i16x8.add'})

    @unittest.skipUnless(shutil.which('llvm-objdump') and shutil.which('node'), 'requires LLVM and Node')
    def test_direct_fixture_rejects_unpriced_simd(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        scalar, vector = (Path(folder.name) / f'{name}.wasm' for name in ('scalar', 'vector'))
        prices = probe.candidate_prices()
        off = probe.direct_inventory(scalar, False, prices)
        self.assertEqual(off['static_occurrences'], 0)
        on = probe.direct_inventory(vector, True, prices)
        self.assertIn('Unpriced SIMD instruction', on['enforcement'])
        # Per shape: two array inputs and one array output (load/store
        # each), plus two loads, one add and a store for wrapping_add.
        # Four extra splat/store/load/extract sequences. Six comparisons
        # each use 2 splat, 3 replace, 2 extract and 4 equality instructions.
        self.assertEqual(on['candidate_simd_static_cost'], 8 * 10 + 4 * 4 + 6 * 11)
        self.assertEqual(on['distinct_opcodes'], 33)
        review = dynamic.candidate_profiler(prices)
        weights = review.OP_WEIGHTS.copy()
        production = probe.profile.OP_WEIGHTS.copy()
        for path, report, per_round in ((scalar, off, 0), (vector, on, 162)):
            rows = dynamic.measure_matrix(review, path.read_bytes(), report, prices)
            self.assertEqual(json.loads(json.dumps(rows)), rows)
            self.assertEqual([row['value'] for row in rows], [0, 1, 17, 1, 0])
            for row in rows:
                self.assertEqual(row['simd_raw'], row['rounds'] * per_round)
                self.assertEqual(row['simd_weighted'], row['simd_raw'])
                self.assertEqual(set(row['simd_executions']), set(report['opcodes']))
            if per_round:
                self.assertEqual(rows[2]['simd_executions']['0x15 i8x16.extract_lane_s'], 17)
                self.assertEqual(rows[2]['simd_executions']['0x21 f64x2.extract_lane'], 34)
                self.assertEqual(rows[2]['simd_executions']['0x53 v128.any_true'], 102)
        self.assertEqual(review.OP_WEIGHTS, weights)
        self.assertEqual(probe.profile.OP_WEIGHTS, production)
        with self.assertRaisesRegex(ValueError, 'Unpriced SIMD instruction'):
            probe.profile.instrument(vector.read_bytes())
        for key in ('0x15 i8x16.extract_lane_s', '0x18 i16x8.extract_lane_s'):
            self.assertEqual(on['opcodes'][key]['explicit'], 1)
        for key in ('0x1f f32x4.extract_lane', '0x21 f64x2.extract_lane'):
            self.assertEqual(on['opcodes'][key]['explicit'], 2)
        debug = Path(folder.name) / 'debug.wasm'
        debug_report = probe.direct_inventory(debug, True, prices, debug=True)
        self.assertEqual(debug_report['opcodes'].keys(), on['opcodes'].keys())
        log = probe.run('node', str(probe.HERE / 'direct-smoke.mjs'), str(scalar), str(vector), str(debug))
        self.assertEqual(log.count('8 integer and 2 float shapes passed'), 3)
        # Exchanging two already priced opcodes preserves the combined
        # instruction count and total price but must fail per-target review.
        on['opcodes']['0x42 f32x4.ne']['explicit'] -= 1
        on['opcodes']['0x48 f64x2.ne']['explicit'] += 1
        with self.assertRaisesRegex(ValueError, 'Direct SIMD inventory changed'):
            probe.check_direct_inventory(on)
        del prices[0x8e]
        partial = probe.direct_inventory(vector, True, prices)
        self.assertIsNone(partial['candidate_simd_static_cost'])
        self.assertEqual(probe.coverage({'direct': partial}, prices)[0], ['0x8e i16x8.add'])

    def test_invalid_candidate_rows_are_refused(self):
        load = '0x00\tv128.load\tload\t1\n'
        cases = {
            'empty': '',
            'duplicate opcode': load + '0x00\tother\tload\t1\n',
            'duplicate mnemonic': load + '0x07\tv128.load\tload\t1\n',
            'wrong class': '0x00\tv128.load\tstore\t1\n',
            'zero price': '0x00\tv128.load\tload\t0\n',
            'nonunit price': '0x00\tv128.load\tload\t2\n',
            'division discount': '0xe7\tf32x4.div\tarithmetic\t1\n',
            'reserved subopcode': '0x9a\treserved\tarithmetic\t1\n',
            'relaxed SIMD': '0x100\trelaxed\tarithmetic\t1\n',
            'negative opcode': '-1\tinvalid\tload\t1\n',
            'truncated row': '0x00\tv128.load\tload\n',
            'extra cell': '0x00\tv128.load\tload\t1\textra\n',
        }
        for case, rows in cases.items():
            with self.subTest(case=case), self.assertRaises(ValueError):
                self.prices(rows)
        with self.assertRaisesRegex(ValueError, 'header'):
            self.prices(load, header='wrong-header\n')

    def test_coverage_accounts_for_every_build_and_reports_unobserved_candidates(self):
        prices = self.prices('0x00\tv128.load\tload\t1\n0x0b\tv128.store\tstore\t1\n')
        reports = {
            'debug-off': {'opcodes': {}},
            'debug-on': {'opcodes': {'0x00 v128.load': {}}},
            'release-on': {'opcodes': {'0xe7 f32x4.div': {}, '0x00 v128.load': {}}},
        }
        self.assertEqual(probe.coverage(reports, prices),
                         (['0xe7 f32x4.div'], ['0x0b v128.store']))
        reports['release-on']['opcodes'] = {'0x0b v128.store': {}}
        self.assertEqual(probe.coverage(reports, prices), ([], []))


if __name__ == '__main__':
    unittest.main()
