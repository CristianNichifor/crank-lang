#!/usr/bin/env python3
"""Attribute process time or user-space instructions to the file guard and the task pool."""
import argparse
import hashlib
import json
from pathlib import Path
import random
import stat
import sys
import time

from completion import publish_completion, single_handoff
from run import ROOT, cachegrind_count, machine, run, summary, worker_observation

GUARD = '    if (executor && !uni_task_files_independent(left,right)) executor=0;'
DISPATCH = '    uni_task_group(pair,2,executor);'


def verify_inputs(folder, report):
    for name in ('left', 'right'):
        path = folder / name
        info = path.stat()
        original = report['inputs'][name]
        if (not stat.S_ISREG(info.st_mode) or info.st_size != original['bytes']
                or hashlib.sha256(path.read_bytes()).hexdigest() != original['sha256']):
            raise AssertionError(f'Input {path} differs from the measured regular file')
    if (folder / 'left').samefile(folder / 'right'):
        raise AssertionError('The controlled diagnostic requires independent files')


def sources(folder):
    direct = (folder / 'crank-sequential/module.c').read_text(encoding='utf-8')
    guarded = (folder / 'crank-guarded/module.c').read_text(encoding='utf-8')
    if 'uni_task_file_pair(' in direct or guarded.count(GUARD) != 1 or guarded.count(DISPATCH) != 1:
        raise AssertionError('Unexpected generated file-pair dispatcher')
    omit_guard = '    (void)left; (void)right;'
    caller_only = '    uni_task_group(pair,2,0);'
    require_guard = '    if (!executor || !uni_task_files_independent(left,right)) __builtin_trap();'
    return {
        'direct': direct,
        'guarded': guarded,
        # Diagnostic only: safe on the two verified independent benchmark files.
        'pool-no-guard': guarded.replace(GUARD, omit_guard),
        # Require the actual guard to succeed, then run both calls on the caller.
        'guard-caller': guarded.replace(GUARD, require_guard).replace(DISPATCH, caller_only),
        'frames-caller': guarded.replace(GUARD, omit_guard).replace(DISPATCH, caller_only),
    }


def measure(folder, output, samples, completion=False, cachegrind=False, wall=False, handoff=False):
    sys.path.insert(0, str(ROOT))
    try:
        from crank_lang.tooling import native_instruction_profile as profile
    finally:
        sys.path.pop(0)
    report = json.loads((folder / 'report.json').read_text())
    expected = report['expected_stdout']
    verify_inputs(folder, report)
    output.mkdir(parents=True, exist_ok=True)
    commands, binaries, hashes = {}, {}, {}
    variants = sources(folder)
    if handoff:
        guarded = variants['guarded']
        if guarded.count('uni_task_group(') != 2 or guarded.count('uni_task_file_pair(') != 2:
            raise AssertionError('Single handoff requires exactly one pair call site and no other task groups')
        variants['handoff'] = single_handoff(guarded)
    if completion:
        variants['published'] = publish_completion(variants['guarded'])
        variants['published-fast-join'] = publish_completion(variants['guarded'], fast_join=True)
    for name, source in variants.items():
        path, binary = output / f'{name}.c', output / name
        path.write_text(source, encoding='utf-8')
        commands[name] = ['clang', '-std=c11', '-O3', '-gline-tables-only', '-ffp-contract=off',
                          '-fno-fast-math', '-fstack-protector-strong', '-fPIE', '-pie', '-DUNI_THREADS=2',
                          '-pthread', str(path), '-o', str(binary), '-lm']
        run(commands[name])
        binaries[name] = binary
        hashes[name] = hashlib.sha256(path.read_bytes()).hexdigest()
        if run([binary], cwd=folder).stdout != expected:
            raise AssertionError(f'Unexpected output from {name}')
    counts = {name: [] for name in binaries}
    orders = []
    rng = random.Random(2026)
    for _ in range(samples):
        order = list(binaries)
        rng.shuffle(order)
        orders.append(order)
        for name in order:
            if wall:
                start = time.perf_counter_ns()
                result = run([binaries[name]], cwd=folder)
                elapsed = time.perf_counter_ns() - start
                if result.stdout != expected:
                    raise AssertionError(f'Timed program {name} did not match the output oracle')
                counts[name].append(elapsed)
                continue
            if cachegrind:
                path = output / f'{name}.cachegrind'
                counts[name].append(cachegrind_count(binaries[name], folder, expected, path))
                continue
            found = profile.count(binaries[name], cwd=folder)
            if found['status'] != 0 or found['stdout'] != expected.encode() or not found['instructions']:
                raise AssertionError(f'Counted program {name} did not match the output oracle')
            counts[name].append(found['instructions'])
    verify_inputs(folder, report)
    method = 'wall_ns' if wall else 'Cachegrind Ir' if cachegrind else 'perf_event_open'
    result = {'method': method, 'machine': machine(),
              'expected_stdout': expected, 'inputs': report['inputs'], 'commands': commands,
              'generated_source_sha256': hashes, 'orders': orders, 'counts': counts,
              'summary': {name: summary(values) for name, values in counts.items()}}
    if handoff:
        result['untimed_handoff'] = worker_observation(folder, expected, source=variants['handoff'], output=output)
    (output / 'attribution.json').write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(result['summary'], indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--benchmark-output', type=Path, default=ROOT / 'outputs/paired-file-read')
    parser.add_argument('--output', type=Path, default=ROOT / 'outputs/paired-file-read-attribution')
    parser.add_argument('--samples', type=int, default=9)
    parser.add_argument('--completion', action='store_true', help='include guarded completion experiments')
    parser.add_argument('--handoff', action='store_true', help='include Linux single-worker handoff')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--wall', action='store_true', help='measure native process elapsed nanoseconds')
    mode.add_argument('--cachegrind', action='store_true', help='use Valgrind Cachegrind Ir instead of perf')
    args = parser.parse_args()
    if sys.platform != 'linux' and not (sys.platform == 'darwin' and args.wall):
        parser.error('requires Linux or macOS with --wall')
    if args.handoff and sys.platform != 'linux':
        parser.error('--handoff requires Linux')
    if args.samples < 2:
        parser.error('two or more samples are required')
    measure(args.benchmark_output.resolve(), args.output.resolve(), args.samples,
            args.completion, args.cachegrind, args.wall, args.handoff)


if __name__ == '__main__':
    main()
