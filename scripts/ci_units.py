#!/usr/bin/env python3
"""Run unittest discovery once and record each discovered test occurrence."""
import argparse
from collections import defaultdict, deque
import json
from pathlib import Path
import time
import traceback
import sys
import unittest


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
        wanted = [{'raw_id': raw, 'occurrence_id': i} for i, raw in enumerate(expected)
                  if i % shard_count == shard_index]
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
        occurrence_ids = [i for i in range(len(all_tests))
                          if shard_index is None or i % shard_count == shard_index]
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
