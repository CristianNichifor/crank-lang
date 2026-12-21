"""Review-only pricing checks, with no production weight changes."""
import csv
import json
import platform
import subprocess
from pathlib import Path
import shutil
import tempfile
import unittest

from tools.profiling.simd_pricing_probe import audit, dynamic, run as probe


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

    @unittest.skipUnless(shutil.which('node'), 'requires Node')
    def test_all_candidates_are_individually_validated_and_rejected_by_production(self):
        prices = probe.candidate_prices()
        snapshot = probe.profile.OP_WEIGHTS.copy()
        review = dynamic.candidate_profiler(prices)
        audit.check_candidates(prices, review)
        # A wrongly classified conversion can leave both raw and weighted
        # totals unchanged, even if it executes on every round.
        classify = review._simd_class
        review._simd_class = lambda op: 'arithmetic' if op == 0xc9 else classify(op)
        with self.assertRaisesRegex(ValueError, '0xc9 i64x2.extend_low_i32x4_u'):
            audit.check_candidates(prices, review)
        self.assertEqual(probe.profile.OP_WEIGHTS, snapshot)

    @unittest.skipUnless(shutil.which('llvm-objdump') and shutil.which('node'), 'requires LLVM and Node')
    def test_full_loop_reconciles_every_candidate_and_measures_sensitivity(self):
        prices = probe.candidate_prices()
        review = dynamic.candidate_profiler(prices)
        binary = dynamic.loop_module()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'loop.wasm'
            path.write_bytes(binary)
            report = probe.inventory(path, True, prices, by_index=True)
            rows = dynamic.measure_loop(review, binary, report, prices)
            self.assertEqual(len(report['opcodes']), 51)
            for row in rows:
                n = row['rounds']
                self.assertEqual(row['simd_executions'], {
                    f'{op:#04x} {name}': n * (60 if op == 0x0c else 1)
                    for op, (name, _, _) in prices.items()})
                self.assertEqual((row['simd_raw'], row['simd_weighted']), (110 * n, 148 * n))
            with self.assertRaisesRegex(ValueError, '0xae i32x4.add'):
                dynamic.measure_loop(review, binary, report, {k: v for k, v in prices.items() if k != 0xae})
            renamed = {**prices, 0x24: ('i8x16.eq', 'compare', 1)}
            with self.assertRaisesRegex(ValueError, 'Candidate mnemonic/class'):
                probe.inventory(path, True, renamed, by_index=True)
            # Synthetic observations never imply a compiler has emitted the op.
            evidence = dict.fromkeys(report['opcodes'], [])
            table = Path(folder) / 'decisions.tsv'
            counts = {'candidate-loop': rows,
                      'direct-on': [{'rounds': 17, 'simd_executions': {'0xae i32x4.add': 34}}],
                      'release-on': [{'rounds': 65, 'simd_executions': {'0xe7 f32x4.div': 16}}],
                      'hosted-release-direct-vector': [{'rounds': 257, 'simd_executions': {}}]}
            probe.write_decisions(table, prices, evidence, counts)
            with table.open() as source:
                decisions = {row['mnemonic']: row for row in csv.DictReader(source, delimiter='\t')}
            self.assertEqual(len(decisions), 51)
            for row in decisions.values():
                self.assertEqual(row['production'], 'unpriced')
                self.assertEqual(row['decision'], 'pending review')
                self.assertEqual(row['compiler_builds'], '')
            self.assertEqual(decisions['v128.const']['candidate_loop_257_delta_plus_one'], str(60 * 257))
            self.assertEqual(decisions['i32x4.add']['direct_matrix_17_delta_plus_one'], '34')
            self.assertEqual(decisions['f32x4.div']['clang_ambient_65_delta_plus_one'], '16')
            self.assertEqual(decisions['f32x4.div']['loop_delta_if_unit'], str(-23 * 257))
            self.assertEqual(decisions['f64x2.div']['loop_delta_if_unit'], str(-15 * 257))

    @unittest.skipUnless(all(shutil.which(tool) for tool in ('clang', 'wasm-ld', 'llvm-objdump', 'node')),
                         'requires Clang Wasm, LLVM and Node')
    def test_clang_ambient_divisions_reconcile_vector_and_scalar_tail_costs(self):
        prices = probe.candidate_prices()
        review = dynamic.candidate_profiler(prices)
        with tempfile.TemporaryDirectory() as folder:
            for enabled in (False, True):
                with self.subTest(enabled=enabled):
                    path = Path(folder) / 'ambient.wasm'
                    report, rows = probe.clang_probe(path, enabled, ['-O2'], prices, review)
                    for row in rows:
                        n = row['rounds']
                        f32 = row['simd_executions'].get('0xe7 f32x4.div', 0)
                        f64 = row['simd_executions'].get('0xf3 f64x2.div', 0)
                        self.assertEqual(row['value'], 3 * n + 5 * ((n + 1) // 2))
                        self.assertEqual(row['scalar_f32_div'] + 4 * f32, n)
                        self.assertEqual(row['scalar_f64_div'] + 2 * f64, (n + 1) // 2)
                        self.assertEqual(row['weighted'] - row['raw'],
                                         n * 5 + ((n + 1) // 2) * 7 + 3 * f32 + f64)
                    for name in ('0xe7 f32x4.div', '0xf3 f64x2.div'):
                        if name in report['opcodes']:
                            self.assertGreater(max(row['simd_executions'][name] for row in rows), 0)
                    if not enabled:
                        self.assertTrue(all(row['simd_raw'] == 0 for row in rows))

    def test_missing_candidate_diagnostic_precedes_dynamic_profiling(self):
        inventory = {'opcodes': {'0x6e i8x16.add': {}, '0xae i32x4.add': {}}}
        with self.assertRaisesRegex(ValueError, 'missing candidate prices: 0x6e i8x16.add, 0xae i32x4.add'):
            dynamic.measure_checksum(None, b'', inventory, {})

    @unittest.skipUnless(shutil.which('clang') and platform.machine().lower() in
                         {'x86_64', 'amd64', 'aarch64', 'arm64'}, 'requires native SIMD host')
    def test_public_native_opt_in_preserves_unused_import_code_and_results(self):
        from crank_lang.backends.c.backend import build
        from crank_lang.backends.c.native_build import host_target
        from crank_lang.frontend.modules import compile_path

        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / 'out'
            source = Path(folder) / 'main.crk'
            generated = set()
            for header, enabled in (('', False), ('import "base:simd"', True), ('import "base:simd"', False)):
                with self.subTest(header=header, enabled=enabled):
                    source.write_text(header + '\nfn main() { assert(int.wrapping_add(1 as u32, 2) == 3) }\n')
                    _, checker, diagnostics, _ = compile_path(source)
                    self.assertEqual(diagnostics, [])
                    build(checker, output, target='native', optimize=True, native_artifact='exe',
                          native_simd=enabled, build_facts=True)
                    facts = json.loads((output / 'build.json').read_text())
                    self.assertEqual('-DUNI_NATIVE_SIMD=1' in facts['compile'], enabled)
                    code = (output / 'module.c').read_bytes()
                    self.assertNotIn(b'vector_size(16)', code)
                    generated.add(code)
                    subprocess.run([output / host_target().program_name], timeout=30, check=True)
            self.assertEqual(len(generated), 1)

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
            probe.profile.instrument(binary, simd_model=None)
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
            probe.profile.instrument(binary, simd_model=None)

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
            probe.profile.instrument(binary, simd_model=None)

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
            probe.profile.instrument(binary, simd_model=None)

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
            probe.profile.instrument(binary, simd_model=None)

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
            probe.profile.instrument(vector.read_bytes(), simd_model=None)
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
