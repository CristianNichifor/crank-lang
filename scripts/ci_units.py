#!/usr/bin/env python3
"""Run unittest discovery once and record each discovered test occurrence."""
import argparse
from collections import defaultdict, deque
import heapq
import json
from pathlib import Path
import time
import traceback
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
TIMES = 'scripts/unit_times.json'
# What a module that unit_times.json does not list is taken to cost.
ASSUMED_SECONDS = 1.5
# stale_times speaks up when this share of the time is in other modules than the file says. On eight runs, times of
# the other seven were off by 0.09 to 0.13, and a table that had gone stale by 0.16 to 0.19.
STALE_SHARE = 0.15
# Keep each expensive setUpClass or cached corpus plan in one process per
# architecture. The combined time still counts toward shard placement.
# See the fixture receipts in the CI guide.
SHARED_FIXTURES = frozenset({
    'test_ci_sharding.CorpusShardInventoryTests',
    'test_config_check.ConfigCheckTests',
    'test_config_hashed.HashedConfigTests',
    'test_csv_counts.CsvCountsTests',
    'test_doc_site.DocSiteTests',
    'test_gzip_tool.GzipToolTests',
    'test_http_service.ServiceTests',
    'test_kv.StoreTests',
    'test_kv_benchmark.WorkloadTests',
    'test_log_summary.LogSummaryTests',
    'test_map_compaction.MapCompactionTests',
    'test_search.SearchTests',
    'test_standard_programs.StandardProgramTests',
    'test_table_store.TableStoreTests',
    'test_tls.ClientTests',
    'test_type_checker_application.TypeCheckerApplicationTests',
    'test_wasi_files.WasiFileTests',
})


def load_times(root=ROOT):
    """Seconds of the slow test modules, and of the slow tests by their full name; empty when the file is unusable."""
    try:
        data = json.loads((Path(root) / TIMES).read_text(encoding='utf-8'))
        return {str(name): float(seconds) for name, seconds in data.items() if 0 < seconds < 86400}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def costs(names, times):
    """Each test's milliseconds: its own time, or an equal part of what its module's other tests leave."""
    members = defaultdict(list)
    for index, name in enumerate(names):
        members[name.split('.')[0]].append(index)
    result = [0] * len(names)
    for module, indices in members.items():
        rest = [index for index in indices if names[index] not in times]
        known = sum(times[names[index]] for index in indices if names[index] in times)
        share = max(times.get(module, ASSUMED_SECONDS) - known, 0) / max(len(rest), 1)
        for index in indices:
            result[index] = round(1000 * times.get(names[index], share))
    return result


def divide(names, shard_count, times):
    """The shard of each discovered test, by time. The same names, count and times always give the same answer.

    Keep modules together to share fixtures. Split modules over a quarter of a shard into classes, then
    split long classes into tests unless their setup is shared explicitly. Assign parts longest first to
    the least loaded shard. Wrong or missing times can make shards uneven but cannot omit tests.
    """
    cost = costs(names, times)
    limit = sum(cost) / shard_count / 4

    def parts(indices, depth):
        groups = defaultdict(list)
        for index in indices:
            groups['.'.join(names[index].split('.')[:depth])].append(index)
        for name, group in groups.items():
            if len(group) == 1 or name in SHARED_FIXTURES or sum(cost[index] for index in group) <= limit:
                yield group
            elif depth <= max(names[index].count('.') for index in group):
                yield from parts(group, depth + 1)
            else:
                yield from ([index] for index in group)
    loads = [(0, shard) for shard in range(shard_count)]
    owner = [0] * len(names)
    # The number of tests breaks ties, so tests without any time are spread as well.
    for total, group in sorted(((sum(cost[index] for index in group), group) for group in parts(range(len(names)), 1)),
                               key=lambda part: (-part[0], part[1][0])):
        load, shard = heapq.heappop(loads)
        heapq.heappush(loads, (load + total + len(group), shard))
        for index in group:
            owner[index] = shard
    return owner


def stale_times(receipts, times=None):
    """What to tell when unit_times.json no longer fits the times in the receipts of all shards, else None.

    Only for information: stale times make the shards uneven, never incomplete. The file is compared in proportion,
    so a runner that is slower for every test does not count.
    """
    times = load_times() if times is None else times
    measured = defaultdict(float)
    for receipt in receipts:
        for outcome in receipt.get('outcomes', ()):
            measured[outcome['raw_id'].split('.')[0]] += outcome.get('seconds') or 0
    total = sum(measured.values())
    if not total:
        return None
    listed = {module: times.get(module, ASSUMED_SECONDS) for module in measured}
    scale = total / sum(listed.values())
    gaps = {module: spent - scale * listed[module] for module, spent in measured.items()}
    share = sum(map(abs, gaps.values())) / 2 / total
    if share < STALE_SHARE:
        return None
    worst = sorted(gaps, key=lambda module: (-abs(gaps[module]), module))[:5]
    return (f'{share:.0%} of the test time is in other modules than {TIMES} says, most in '
            + ', '.join(f'{module} ({measured[module]:.0f} s, listed as {scale * listed[module]:.0f} s)' for module in worst)
            + '. docs/guides/ci.md says how to refresh it.')


def flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from flatten(item)
        else:
            yield item


def validate_receipt(receipt):
    """Reject partial success; repeated raw IDs require distinct occurrences."""
    if not isinstance(receipt, dict) or receipt.get('format') != 'unified.units.v1':
        raise ValueError('invalid unit receipt format')
    if receipt.get('complete') is not True or receipt.get('passed') is not True:
        raise ValueError('unit receipt is incomplete or failed')
    if receipt.get('loader_errors') != [] or receipt.get('runner_error') is not None:
        raise ValueError('unit discovery or runner failed')
    expected = receipt.get('expected')
    occurrences = receipt.get('expected_occurrences')
    outcomes = receipt.get('outcomes')
    if not isinstance(expected, list) or not expected or not all(isinstance(x, str) for x in expected):
        raise ValueError('unit discovery inventory is missing or empty')
    shard_index = receipt.get('shard_index')
    shard_count = receipt.get('shard_count')
    if shard_index is None and shard_count is None:
        wanted = [{'raw_id': raw, 'occurrence_id': i} for i, raw in enumerate(expected)]
    else:
        if (type(shard_index) is not int or type(shard_count) is not int
                or shard_count < 1 or not 0 <= shard_index < shard_count):
            raise ValueError('invalid unit shard identity')
        owner = divide(expected, shard_count, load_times())
        wanted = [{'raw_id': raw, 'occurrence_id': i} for i, raw in enumerate(expected) if owner[i] == shard_index]
    if occurrences != wanted or not isinstance(outcomes, list) or len(outcomes) != len(wanted):
        raise ValueError('unit occurrence inventory does not match discovery')
    selected_ids = {item['occurrence_id'] for item in wanted}
    seen = set()
    for item in outcomes:
        if not isinstance(item, dict):
            raise ValueError('malformed unit outcome')
        index = item.get('occurrence_id')
        if type(index) is not int or index in seen or index not in selected_ids:
            raise ValueError('duplicate or invalid unit occurrence')
        seen.add(index)
        if item.get('raw_id') != expected[index] or item.get('id') != expected[index]:
            raise ValueError('unit outcome identity differs from discovery')
        if item.get('outcome') not in {'ok', 'skipped', 'expected_failure'}:
            raise ValueError('unsuccessful unit outcome')
        if item['outcome'] == 'skipped' and not isinstance(item.get('reason'), str):
            raise ValueError('unit skip reason missing')
        subtests = item.get('subtests')
        if not isinstance(subtests, list):
            raise ValueError('unit subtest inventory missing')
        for sub in subtests:
            if not isinstance(sub, dict) or sub.get('outcome') not in {'ok', 'skipped'}:
                raise ValueError('unsuccessful unit subtest')
            if sub['outcome'] == 'skipped' and not isinstance(sub.get('reason'), str):
                raise ValueError('subtest skip reason missing')
    if seen != selected_ids:
        raise ValueError('unit outcomes do not cover the shard occurrence inventory')
    events = receipt.get('fixture_events')
    if not isinstance(events, list) or any(not isinstance(e, dict) or e.get('outcome') != 'skipped'
                                        or not isinstance(e.get('reason'), str) for e in events):
        raise ValueError('unit fixture failed or inventory missing')
    return True


class ReceiptResult(unittest.TextTestResult):
    def __init__(self, stream, descriptions, verbosity, receipt, tests, occurrence_ids):
        super().__init__(stream, descriptions, verbosity)
        self.receipt = receipt
        self.current = None
        self.pending = defaultdict(deque)
        self.metadata = {}
        self.mark = time.monotonic()
        for i, test in zip(occurrence_ids, tests):
            self.pending[test.id()].append(i)
            cls = type(test)
            self.metadata[i] = (cls.__module__, cls.__module__ + '.' + cls.__qualname__)

    def startTest(self, test):
        super().startTest(test)
        index = self.pending[test.id()].popleft()
        self.current = {'id': test.id(), 'raw_id': test.id(), 'occurrence_id': index,
                        'outcome': 'running', 'subtests': []}
        self.receipt['outcomes'].append(self.current)

    def stopTest(self, test):
        if self.current and self.current['outcome'] == 'running':
            self.current['outcome'] = 'ok'
        if self.current:
            # From the end of the test before it, so class and module set-up counts. test_selection.py reads it.
            now = time.monotonic()
            self.current['seconds'], self.mark = round(now - self.mark, 3), now
        self.current = None
        super().stopTest(test)

    def _mark(self, test, outcome, err=None, reason=None):
        item = self.current
        if item is None:
            item = {'id': test.id(), 'outcome': outcome}
            self.receipt['fixture_events'].append(item)
        item['outcome'] = outcome
        if err is not None:
            item['detail'] = ''.join(traceback.format_exception(*err))
        if reason is not None:
            item['reason'] = str(reason)
        return item

    def addSuccess(self, test):
        super().addSuccess(test)
        self._mark(test, 'ok')

    def addError(self, test, err):
        super().addError(test, err)
        self._mark(test, 'error', err)

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self._mark(test, 'failure', err)

    def addExpectedFailure(self, test, err):
        super().addExpectedFailure(test, err)
        self._mark(test, 'expected_failure', err)

    def addUnexpectedSuccess(self, test):
        super().addUnexpectedSuccess(test)
        self._mark(test, 'unexpected_success')

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        if self.current is not None and test.id() != self.current['raw_id']:
            self.current['subtests'].append({'id': test.id(), 'outcome': 'skipped', 'reason': str(reason)})
            return
        self._mark(test, 'skipped', reason=reason)
        if self.current is not None:
            return
        # unittest reports setup fixture skips without startTest/stopTest.
        description = test.id()
        for kind, field in (('setUpModule', 0), ('setUpClass', 1)):
            prefix = kind + ' ('
            if description.startswith(prefix) and description.endswith(')'):
                scope = description[len(prefix):-1]
                for raw, pending in self.pending.items():
                    for index in list(pending):
                        if self.metadata[index][field] == scope:
                            pending.remove(index)
                            self.receipt['outcomes'].append({'id': raw, 'raw_id': raw,
                                'occurrence_id': index, 'outcome': 'skipped', 'reason': str(reason),
                                'fixture': description, 'subtests': []})
                return

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        item = {'id': subtest.id(), 'outcome': 'ok' if err is None else 'failure'}
        if err is not None:
            item['detail'] = ''.join(traceback.format_exception(*err))
            self.current['outcome'] = 'failure'
        self.current['subtests'].append(item)


def run(tests_path, receipt_path, shard_index=None, shard_count=None):
    if (shard_index is None) != (shard_count is None):
        raise ValueError('unit shard index and count must be supplied together')
    if shard_index is not None and (type(shard_index) is not int or type(shard_count) is not int
                                    or shard_count < 1 or not 0 <= shard_index < shard_count):
        raise ValueError('invalid unit shard identity')
    sys.path.insert(0, str(tests_path.resolve().parent))
    receipt = {'format': 'unified.units.v1', 'expected': [], 'expected_occurrences': [],
               'loader_errors': [], 'outcomes': [], 'fixture_events': [],
               'runner_error': None, 'complete': False, 'passed': False}
    if shard_index is not None:
        receipt.update(shard_index=shard_index, shard_count=shard_count)
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    def save():
        receipt_path.write_text(json.dumps(receipt, indent=2) + '\n')
    save()  # A killed discovery/run leaves explicit incomplete evidence.
    try:
        loader = unittest.TestLoader()
        suite = loader.discover(str(tests_path), pattern='test_*.py')
        tests = list(flatten(suite))
        all_tests = tests
        owner = [None] * len(all_tests) if shard_index is None else divide([test.id() for test in all_tests], shard_count,
                                                                           load_times())
        occurrence_ids = [i for i in range(len(all_tests)) if owner[i] == shard_index]
        tests = [all_tests[i] for i in occurrence_ids]
        if not tests:
            raise ValueError('unit shard has no discovered test occurrences')
        receipt['expected'] = [test.id() for test in all_tests]
        receipt['expected_occurrences'] = [{'raw_id': all_tests[i].id(), 'occurrence_id': i}
                                           for i in occurrence_ids]
        receipt['loader_errors'] = list(loader.errors)
        save()
        def result_class(stream, descriptions, verbosity):
            return ReceiptResult(stream, descriptions, verbosity, receipt, tests, occurrence_ids)
        runner_suite = unittest.TestSuite(tests) if shard_index is not None else suite
        result = unittest.TextTestRunner(verbosity=2, resultclass=result_class).run(runner_suite)
        receipt['outcomes'].sort(key=lambda item: item['occurrence_id'])
        receipt['complete'] = len(receipt['outcomes']) == len(tests)
        receipt['passed'] = result.wasSuccessful() and not loader.errors
        receipt['counts'] = {'expected': len(tests), 'completed': len(receipt['outcomes']),
            'failures': len(result.failures), 'errors': len(result.errors), 'skipped': len(result.skipped)}
        try:
            validate_receipt(receipt)
        except ValueError:
            receipt['passed'] = False
    except (Exception, KeyboardInterrupt):
        receipt['runner_error'] = traceback.format_exc()
        receipt['passed'] = False
        print(receipt['runner_error'], file=sys.stderr)
    finally:
        save()
    return 0 if receipt['passed'] else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tests', required=True, type=Path)
    parser.add_argument('--receipt', required=True, type=Path)
    parser.add_argument('--shard-index', type=int)
    parser.add_argument('--shard-count', type=int)
    args = parser.parse_args()
    return run(args.tests, args.receipt, args.shard_index, args.shard_count)


if __name__ == '__main__':
    raise SystemExit(main())
