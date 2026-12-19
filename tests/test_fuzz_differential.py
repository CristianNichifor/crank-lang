"""Deterministic seed set for the differential fuzzer (fuzz_differential.py).

Each seed's program must print the same bytes and reach the same outcome
(success or trap) on the interpreter, native C, Clang Wasm and Direct Wasm.
The longer run is `python3 tools/checks/fuzz_differential.py --seeds 0:500 --jobs 4`.
"""
import os
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools.checks import fuzz_differential as fuzz  # noqa: E402

SEEDS = range(8)


class GeneratorTests(unittest.TestCase):
    def test_generation_is_deterministic(self):
        for seed in SEEDS:
            self.assertEqual(fuzz.generate(seed), fuzz.generate(seed))

    def test_generation_does_not_depend_on_the_hash_seed(self):
        script = ("import sys; from tools.checks import fuzz_differential as f; "
                  "sys.stdout.write(''.join(g(s) for g in f.GENERATORS.values() for s in range(60)))")
        programs = [subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True,
                                   cwd=Path(__file__).resolve().parents[1], env={**os.environ, "PYTHONHASHSEED": seed}).stdout
                    for seed in ("1", "2")]
        self.assertGreater(len(programs[0]), 1000)
        self.assertEqual(*programs)

    def test_generated_programs_check(self):
        from tools.checks.conformance import checked
        with tempfile.TemporaryDirectory() as temp:
            for seed in range(60):
                path = Path(temp) / f'{seed}.crk'
                path.write_text(fuzz.generate(seed))
                checked(path)

    def test_elision_programs_check(self):
        from tools.checks.conformance import checked
        with tempfile.TemporaryDirectory() as temp:
            for seed in range(40):
                self.assertEqual(fuzz.generate_elision(seed), fuzz.generate_elision(seed))
                path = Path(temp) / f'{seed}.crk'
                path.write_text(fuzz.generate_elision(seed))
                checked(path)

    def test_elision_programs_end_with_at_most_one_predicted_trap(self):
        for seed in range(40):
            generator = fuzz.ElisionGen(seed)
            lines = generator.program().splitlines()
            risky = {line for traps, line in generator.calls if traps}
            trapping = [index for index, line in enumerate(lines) if line in risky]
            with self.subTest(seed=seed):
                self.assertLessEqual(len(trapping), 1)
                if trapping:
                    self.assertEqual(trapping[0], len(lines) - 2)


@unittest.skipUnless(shutil.which('node') and shutil.which('clang'), 'Node and Clang are required')
class SeedSetDifferentialTests(unittest.TestCase):
    def test_fuzz_cli_smoke(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as temp:
            result = subprocess.run([sys.executable, root / 'crank', 'fuzz', '--seed', '0', '--json'],
                                    cwd=temp, capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            report = json.loads(result.stdout)
            self.assertTrue(report['ok'])
            self.assertEqual(report['entries'][0]['seed'], 0)
            self.assertEqual(report['entries'][0]['outcome'], 'agreed')
            self.assertEqual(list(Path(temp).iterdir()), [])

    def test_seed_set_agrees_across_backends(self):
        entries = [fuzz.check_seed(seed) for seed in SEEDS]
        for entry in entries:
            with self.subTest(seed=entry['seed']):
                self.assertEqual(entry['outcome'], 'agreed', entry)
        statuses = {entry['status'] for entry in entries}
        self.assertIn('exit:0', statuses)
        self.assertIn('trap', statuses)

    def test_elision_seed_set_agrees_across_backends(self):
        entries = [fuzz.check_seed(seed, profile='elision') for seed in SEEDS]
        for entry in entries:
            with self.subTest(seed=entry['seed']):
                self.assertEqual(entry['outcome'], 'agreed', entry)
        self.assertIn('trap', {entry['status'] for entry in entries})

    def test_simd_all_shapes_agree_without_traps(self):
        for seed in SEEDS:
            with self.subTest(seed=seed):
                entry = fuzz.check_seed(seed, profile='simd')
                self.assertEqual(entry['outcome'], 'agreed', entry)
                self.assertEqual(entry['status'], 'exit:0')

    def test_native_keeps_output_printed_before_a_trap(self):
        source = 'fn main() {\n    print(375)\n    let x: i32 = 2147483647\n    print(x + 1)\n}\n'
        with tempfile.TemporaryDirectory() as temp:
            results = fuzz.execute(source, temp)
        self.assertIsNone(fuzz.divergence(results), results)
        self.assertEqual(results['native'], {'status': 'trap', 'output': b'375\n'})


if __name__ == '__main__':
    unittest.main()
