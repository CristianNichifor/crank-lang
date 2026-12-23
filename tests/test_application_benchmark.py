"""The local application comparison: checked samples, fixed inputs, paired medians, RSS and separate builds."""
import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import tempfile
import unittest

from tools.bench import benchmark_applications as apps
from tools.bench import benchmark_programs as bench

# sha256 of the seeded log inputs and of the reference model's output for them.
PINNED = {
    'small': ('b88d7969ac94b6e0be209bbf9840d045164947cbafdcdea721e33c340e615c70',
              'b4fd1a7c7522a7b740f00a4e83f0b9e474c5c9cf6f4ba26fe0f0072621b28494'),
    'medium': ('6ab66fdd4daaef5a90a088cd4c69e7a6ca90a3f3eb7ae24a99361b49843ca023',
               '0c439530cc927fae1cb344130f895921366d39d0109c57f0d51ebde25d08965b'),
}
TOOLS = {name: None for name in ('clang', 'rustc', 'go', 'node', 'zig')}


def record(base, candidate, seed='seed'):
    orders = [list(apps.ARMS) for _ in base]
    return {'rounds': len(base), 'orders': orders, apps.BASE: bench.summarize(list(base)),
            apps.CANDIDATE: bench.summarize(list(candidate)), 'paired': apps.paired(base, candidate, seed)}


class PairedTests(unittest.TestCase):
    def test_ratio_is_taken_within_a_round_and_not_from_the_medians(self):
        found = apps.paired([10.0, 20.0, 40.0], [20.0, 20.0, 10.0], 'seed')
        self.assertEqual(found['ratios'], [2.0, 1.0, 0.25])
        self.assertEqual(found['median_ratio'], 1.0)
        self.assertEqual((found['min_ratio'], found['max_ratio'], found['candidate_faster_rounds']), (0.25, 2.0, 1))
        low, high = found['interval95']
        self.assertTrue(0.25 <= low <= found['median_ratio'] <= high <= 2.0)

    def test_interval_depends_only_on_the_samples_and_the_seed(self):
        base, candidate = [5.0, 6.0, 7.0, 8.0, 9.0], [5.5, 5.4, 7.7, 8.0, 8.1]
        self.assertEqual(apps.paired(base, candidate, 'a'), apps.paired(base, candidate, 'a'))
        self.assertEqual(apps.paired(base, base, 'a')['interval95'], [1.0, 1.0])

    def test_unpaired_samples_are_refused(self):
        for base, candidate in (([1.0, 2.0], [1.0]), ([], [])):
            with self.assertRaises(ValueError):
                apps.paired(base, candidate, 'seed')


class SampleCheckTests(unittest.TestCase):
    def test_complete_record_passes(self):
        apps.check_samples(record([1.0, 2.0, 3.0], [1.5, 2.5, 2.0]))

    def test_malformed_records_are_refused(self):
        def missing(found): found[apps.BASE]['samples_ms'].pop()
        def zero(found): found[apps.CANDIDATE]['samples_ms'][0] = 0.0
        def infinite(found): found[apps.BASE]['samples_ms'][1] = float('inf')
        def one_sided(found): found['orders'][0] = [apps.BASE, apps.BASE]
        def stale_ratio(found): found['paired']['ratios'][0] *= 0.5
        def stale_median(found): found[apps.BASE]['median_ms'] += 1
        def short(found): found['orders'].pop()
        for damage in (missing, zero, infinite, one_sided, stale_ratio, stale_median, short):
            with self.subTest(damage=damage.__name__):
                found = record([1.0, 2.0, 3.0], [1.5, 2.5, 2.0])
                damage(found)
                with self.assertRaises(ValueError):
                    apps.check_samples(found)


class InputTests(unittest.TestCase):
    def test_seeded_inputs_and_reference_outputs_are_the_pinned_bytes(self):
        selected = apps.cases('log-summary', ('small', 'medium'))
        digests = apps.input_digests(selected)
        for size, (data, stdout) in PINNED.items():
            self.assertEqual((digests[size]['input_sha256'], digests[size]['expected_stdout_sha256'],
                              digests[size]['expected_status']), (data, stdout, 0))
        names = [case.name for case in selected]
        self.assertNotIn('large', names)
        self.assertIn('long-lines', names)  # edge cases are always validated
        self.assertEqual([case.name for case in apps.cases('log-summary', ('small',))].count('medium'), 0)

    def test_a_fresh_interpreter_with_another_hash_seed_generates_the_same_cases(self):
        child = apps.start_fresh_digests('log-summary', ('small',))
        out, err = child.communicate(timeout=120)
        self.assertEqual(child.returncode, 0, err.decode(errors='replace'))
        here = apps.input_digests(apps.cases('log-summary', ('small',)))
        apps.verify_inputs(here, json.loads(out))
        self.assertEqual(json.loads(out)['small']['input_sha256'], PINNED['small'][0])

    def test_a_changed_or_missing_case_is_reported_by_name(self):
        here = {'small': {'input_sha256': 'a'}, 'one': {'input_sha256': 'b'}}
        apps.verify_inputs(here, json.loads(json.dumps(here)))
        for fresh in ({'small': {'input_sha256': 'x'}, 'one': {'input_sha256': 'b'}}, {'one': {'input_sha256': 'b'}}):
            with self.assertRaisesRegex(ValueError, r"not deterministic: \['small'\]"):
                apps.verify_inputs(here, fresh)


@unittest.skipUnless(os.name == 'posix', 'shell scripts stand in for the programs')
class RuntimeTests(unittest.TestCase):
    """The round loop on stand-in programs, so it needs no compiler."""
    CASE = bench.Case('small', b'in\n', b'ok\n')

    def programs(self, folder, candidate_output):
        for arm, output in ((apps.BASE, 'ok'), (apps.CANDIDATE, candidate_output)):
            path = bench.artifact(folder, arm)
            path.parent.mkdir(parents=True)
            path.write_text(f'#!/bin/sh\ncat >/dev/null\necho {arm} >> "$0.runs"\necho {output}\n')
            path.chmod(0o755)

    def test_rounds_alternate_and_every_run_is_counted(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            self.programs(folder, 'ok')
            found = apps.runtime(folder, self.CASE, TOOLS, 6, 'seed')
            apps.check_samples(found)
            self.assertEqual(found['first_runs'], {apps.CANDIDATE: 3, apps.BASE: 3})
            self.assertTrue(all(a != b for a, b in zip(found['orders'], found['orders'][1:])))
            self.assertEqual(found, {**apps.runtime(folder, self.CASE, TOOLS, 6, 'seed'),
                                     **{key: found[key] for key in (*apps.ARMS, 'paired')}})
            for arm in apps.ARMS:
                # One unmeasured run and six measured ones, twice.
                runs = Path(str(bench.artifact(folder, arm)) + '.runs').read_text().split()
                self.assertEqual(runs, [arm] * 14)
                self.assertEqual(len(found[arm]['samples_ms']), 6)
            self.assertEqual(found['paired']['median_ratio'], statistics.median(found['paired']['ratios']))

    def test_one_wrong_byte_of_output_stops_the_measurement(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            self.programs(folder, 'oK')
            with self.assertRaisesRegex(ValueError, 'unified-release/small: expected'):
                apps.runtime(folder, self.CASE, TOOLS, 3, 'seed')
            with self.assertRaisesRegex(ValueError, 'unified-release/small: expected'):
                apps.validate(folder, [self.CASE], TOOLS)

    @unittest.skipUnless(sys.platform.startswith('linux') and shutil.which('clang'), 'Linux wait4 collector required')
    def test_peak_rss_runs_are_checked_too(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            self.programs(folder, 'ok')
            found = apps.peak_rss(folder, self.CASE, 2)
            for arm in apps.ARMS:
                self.assertEqual(len(found[arm]['samples_kib']), 2)
                self.assertGreater(found[arm]['median_kib'], 0)
            bench.artifact(folder, apps.BASE).write_text('#!/bin/sh\ncat >/dev/null\necho no\n')
            with self.assertRaisesRegex(ValueError, 'c/small: expected'):
                apps.peak_rss(folder, self.CASE, 1)


@unittest.skipUnless(sys.platform.startswith('linux') and shutil.which('clang'), 'Linux and clang required')
class SampleRunTests(unittest.TestCase):
    """One short run of the real driver: both builds, all checks, one report."""
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.folder = Path(temp.name) / 'run'
        cls.completed = subprocess.run(
            [sys.executable, bench.ROOT / 'tools/bench/benchmark_applications.py', '--sizes', 'small', '--rounds', '4',
             '--build-samples', '2', '--rss-samples', '2', '--instruction-samples', '2', '--output', cls.folder],
            capture_output=True, timeout=900)
        if cls.completed.returncode:
            raise AssertionError(cls.completed.stderr.decode(errors='replace'))
        cls.report = json.loads((cls.folder / 'report.json').read_text())

    def test_inputs_and_outputs_are_the_pinned_ones(self):
        report = self.report
        self.assertTrue(report['inputs_reproduced_in_fresh_interpreter'])
        self.assertEqual(report['inputs']['small']['sha256'], PINNED['small'][0])
        self.assertEqual(report['input_digests']['small']['expected_stdout_sha256'], PINNED['small'][1])
        self.assertEqual(report['validation']['checks'], 2 * len(report['validation']['cases']))
        self.assertIn('long-lines', report['validation']['cases'])
        self.assertNotIn('medium', report['validation']['cases'])

    def test_runtime_samples_are_paired_and_complete(self):
        found = self.report['runtime']['small']
        apps.check_samples(found)
        self.assertEqual(found['rounds'], 4)
        self.assertEqual(found['first_runs'], {apps.CANDIDATE: 2, apps.BASE: 2})
        self.assertEqual(len(found['paired']['ratios']), 4)
        self.assertEqual(list(self.report['runtime']), ['small'])

    def test_memory_and_instructions_come_from_checked_runs(self):
        rss = self.report['peak_rss']['small']
        for arm in apps.ARMS:
            self.assertEqual(len(rss[arm]['samples_kib']), 2)
            self.assertGreater(rss[arm]['median_kib'], 0)
        counts = self.report['instructions']['small']
        if 'unavailable' in counts:
            self.assertTrue(counts['unavailable'])
        else:
            for arm in apps.ARMS:
                self.assertEqual(len(counts[arm]['samples']), 2)
                # A fixed input and binary: the two counts differ by loader jitter only.
                self.assertLess(max(counts[arm]['samples']) - min(counts[arm]['samples']),
                                0.01 * counts[arm]['median'])
            self.assertEqual(counts['ratio'], counts[apps.CANDIDATE]['median'] / counts[apps.BASE]['median'])

    def test_builds_are_timed_apart_from_the_measured_binaries(self):
        build = self.report['build']
        for arm in apps.ARMS:
            self.assertEqual(len(build[arm]['samples_ms']), 2)
            self.assertIn(str(self.folder / 'build-timing' / arm), ' '.join(build[arm]['command']))
            self.assertNotIn('build-timing', ' '.join(self.report['launch_commands'][arm]))
            self.assertEqual(bench.digest(bench.artifact(self.folder, arm).read_bytes()),
                             self.report['artifacts'][arm]['sha256'])
        self.assertGreater(self.report['utc_end'], self.report['utc_start'])

    def test_summary_names_every_measured_number(self):
        text = (self.folder / 'report.md').read_text()
        self.assertEqual(text, apps.table(self.report))
        self.assertIn(text, self.completed.stdout.decode())
        for heading in ('Paired ratio', '95% interval', 'Crank RSS KiB', 'Instruction ratio', 'Same artifact every build'):
            self.assertIn(heading, text)

    def test_too_few_rounds_is_a_usage_error(self):
        run = subprocess.run([sys.executable, bench.ROOT / 'tools/bench/benchmark_applications.py', '--rounds', '2'],
                             capture_output=True, timeout=120)
        self.assertEqual(run.returncode, 2)
        self.assertIn(b'--rounds must be at least 3', run.stderr)


if __name__ == '__main__':
    unittest.main()
