#!/usr/bin/env python3
"""Run every units and corpus shard concurrently in one checkout.

Each shard is an ordinary `crank verify --phase P --shard-index I
--shard-count N` process writing to its own default evidence directory. After
all shards finish, the summary applies the same per-receipt inventory and
shard-union checks as the CI aggregate, so a parallel pass covers exactly the
tests and fixtures of the serial gate. Wasmtime remains a separate phase.
"""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.ci_aggregate import SHARD_COUNTS, check_inventory, validate_shard_unions  # noqa: E402

PHASES = {'all': ('units', 'corpus'), 'units': ('units',), 'corpus': ('corpus',)}


def plan(phase='all'):
    if phase not in PHASES:
        raise ValueError(f'unknown verify phase: {phase}')
    return [(name, index, SHARD_COUNTS[name]) for name in PHASES[phase]
            for index in range(SHARD_COUNTS[name])]


def shard_label(name, index, count):
    return f'{name} {index + 1}/{count}'


def validate_reports(shards, reports):
    """Return a list of errors; an empty list means the union is complete."""
    errors = []
    for (name, index, count), report in zip(shards, reports):
        label = shard_label(name, index, count)
        if not isinstance(report, dict):
            errors.append(f'{label}: report missing or malformed')
            continue
        if (report.get('format') != 'unified.conformance.v2' or report.get('phase') != name
                or report.get('shard_index') != index or report.get('shard_count') != count):
            errors.append(f'{label}: report identity differs from the requested shard')
            continue
        if report.get('complete') is not True or not report.get('results') or \
                any(result.get('passed') is not True for result in report['results']):
            errors.append(f'{label}: shard is incomplete or failed')
            continue
        try:
            check_inventory(name, report)
        except (ValueError, TypeError, KeyError) as error:
            errors.append(f'{label}: {error}')
    if errors:
        return errors
    for name in dict.fromkeys(name for name, _, _ in shards):
        group = [report for (phase, _, _), report in zip(shards, reports) if phase == name]
        try:
            validate_shard_unions(name, group)
        except (ValueError, TypeError, KeyError) as error:
            errors.append(str(error))
    return errors


def _stop(processes):
    for process in processes:
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
    for process in processes:
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()


def run_parallel(phase='all', jobs=None, *, stream=sys.stdout, checked_docs=(), doc_evaluate=None):
    from tools.checks.conformance import default_output_dir, verify_checked_docs
    if phase == 'docs' and not checked_docs:
        raise ValueError('--phase docs requires --checked-docs PATH')
    if jobs is not None and (type(jobs) is not int or jobs < 1):
        raise ValueError('--jobs must be a positive integer')
    shards = [] if phase == 'docs' else plan(phase)
    jobs = len(shards) if jobs is None else jobs
    docs_report = None
    if checked_docs:
        if doc_evaluate is None:
            raise ValueError("checked docs require the command's example evaluator")
        docs_report = verify_checked_docs(checked_docs, doc_evaluate, default_output_dir(f"parallel-{phase}"),
                                           show=lambda message: print(message, file=stream))
    if phase == 'docs':
        return 0 if docs_report["ok"] else 1
    directories = [default_output_dir(*shard) for shard in shards]
    for directory in directories:
        directory.mkdir(parents=True, exist_ok=True)
        # A shard that dies before writing must not be judged by an old report.
        (directory / 'report.json').unlink(missing_ok=True)
    started = time.monotonic()
    pending = list(range(len(shards)))
    running = {}
    elapsed = [None] * len(shards)
    codes = [None] * len(shards)
    logs = [directory / 'verify.log' for directory in directories]
    print(f'Running {len(shards)} shards with {jobs} concurrent processes', file=stream, flush=True)
    try:
        while pending or running:
            while pending and len(running) < jobs:
                index = pending.pop(0)
                name, shard, count = shards[index]
                command = [sys.executable, str(ROOT / 'crank'), 'verify', '--phase', name,
                           '--shard-index', str(shard), '--shard-count', str(count)]
                with logs[index].open('wb') as log:
                    process = subprocess.Popen(command, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
                                               stdin=subprocess.DEVNULL, start_new_session=True)
                running[index] = (process, time.monotonic())
            time.sleep(0.2)
            for index, (process, start) in list(running.items()):
                if process.poll() is not None:
                    codes[index] = process.returncode
                    elapsed[index] = time.monotonic() - start
                    del running[index]
                    status = 'ok' if process.returncode == 0 else f'FAILED ({process.returncode})'
                    print(f'  {shard_label(*shards[index]):<12} {status:<12} {elapsed[index]:7.1f}s',
                          file=stream, flush=True)
    except BaseException:
        _stop([process for process, _ in running.values()])
        raise
    wall = time.monotonic() - started
    reports = []
    for directory in directories:
        try:
            reports.append(json.loads((directory / 'report.json').read_text()))
        except (OSError, json.JSONDecodeError):
            reports.append(None)
    errors = validate_reports(shards, reports)
    if docs_report is not None and not docs_report["ok"]:
        errors.append("checked documentation failed")
    errors[:0] = [f'{shard_label(*shard)}: exit {code}; see {log}'
                  for shard, code, log in zip(shards, codes, logs) if code != 0]
    rows = []
    for shard, report, seconds, code, log in zip(shards, reports, elapsed, codes, logs):
        rows.append({'phase': shard[0], 'shard_index': shard[1], 'shard_count': shard[2],
                     'returncode': code, 'elapsed_seconds': round(seconds, 2),
                     'passed': report.get('passed') if isinstance(report, dict) else None,
                     'total': report.get('total') if isinstance(report, dict) else None,
                     'log': str(log.relative_to(ROOT))})
    summary = {'format': 'unified.verify-parallel.v1', 'phase': phase, 'jobs': jobs,
               'wall_seconds': round(wall, 2), 'shards': rows, 'errors': errors,
               'passed': not errors}
    if docs_report is not None:
        summary['checked_docs'] = docs_report
    destination = ROOT / 'outputs' / 'conformance' / f'parallel-{phase}.json'
    destination.write_text(json.dumps(summary, indent=2) + '\n')
    print(f'\n{"shard":<12} {"exit":>4} {"cases":>11} {"seconds":>8}', file=stream)
    for row in rows:
        cases = f"{row['passed']}/{row['total']}" if row['total'] is not None else '-'
        print(f"{shard_label(row['phase'], row['shard_index'], row['shard_count']):<12} "
              f"{row['returncode']:>4} {cases:>11} {row['elapsed_seconds']:>8.1f}", file=stream)
    for error in errors:
        print('FAIL ' + error, file=stream)
    verdict = 'passed' if not errors else 'FAILED'
    print(f'Parallel {phase} verification {verdict} in {wall:.1f}s '
          f'(shard union {"validated" if not errors else "not validated"}); {destination.relative_to(ROOT)}',
          file=stream, flush=True)
    return 0 if not errors else 1


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--phase', choices=tuple(PHASES), default='all')
    parser.add_argument('--jobs', type=int)
    options = parser.parse_args()
    raise SystemExit(run_parallel(options.phase, options.jobs))
