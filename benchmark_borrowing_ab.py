"""Bounded Direct Wasm A/B for #35, with separate no-clock preflight."""
import argparse
import json
from pathlib import Path
import random
import shutil
import sys
import tarfile

import benchmark_borrowing as b

REFS = {
    'baseline': '60b06b1fd613dee36a5eab7985d61bd339d19d01',
    'candidate': 'c30f465668142d3d39697b649cc43aad56ad02d0',
}
ITERATIONS = 10000
ROUNDS = 3
MODES = {'first': 0, 'fourth': 3}
FUNCTIONS = ('benchmark', 'control')
METRICS = ('guest_ms', 'compile_ms', 'instantiate_ms', 'process_ms')
SHARED = {str(b.PROGRAM), 'borrowing_wasm_runner.mjs', 'wasm-runtime.mjs',
          'benchmark_borrowing.py', 'benchmark_config_arena.py', 'tests/test_borrowing_workload.py'}
FORMAT = 'unified.borrowing-ab.v1'


def write(path, value):
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + '\n')


def source(dest, variant):
    return dest / variant / 'source'


def artifact_pins(dest):
    result = {}
    for variant in REFS:
        direct = dest / variant / 'direct'
        result[variant] = {name: {'sha256': b.arena.sha((direct / name).read_bytes()),
                                  'bytes': (direct / name).stat().st_size}
                           for name in ('module.wasm', 'module.json', 'module.ir.json')}
        result[variant]['memory_limits'] = b.arena.memory_limits((direct / 'module.wasm').read_bytes())
    return result


def shared_pins(snapshots):
    base, candidate = (snapshots[name]['sources'] for name in REFS)
    identical = SHARED | {name for name in base.keys() | candidate.keys()
                          if name.startswith('core/') and name.endswith('.crk')}
    for name in sorted(identical):
        if name not in base or base[name] != candidate.get(name):
            raise AssertionError('Changed workload, oracle or host support: ' + name)
    for name in SHARED:
        if b.arena.sha((b.ROOT / name).read_bytes()) != base[name]:
            raise AssertionError('Harness support differs from shared snapshots: ' + name)
    return {name: base[name] for name in sorted(identical)}


def snapshots(dest):
    if b.control.git('rev-parse', REFS['candidate'] + '^').strip() != REFS['baseline']:
        raise AssertionError('Candidate parent is not the prescribed baseline')
    result = {}
    for variant, commit in REFS.items():
        root = source(dest, variant)
        root.mkdir(parents=True)
        archive = root.parent / 'source.tar'
        b.control.git('archive', '--format=tar', '--output', str(archive), commit)
        with tarfile.open(archive) as stream:
            stream.extractall(root, filter='data')
        result[variant] = {'commit': commit, 'archive_sha256': b.arena.sha(archive.read_bytes()),
                           'sources': b.control.pins(root)}
    return result


def oracle_jobs():
    return [(variant, function, count, warmups) for variant in REFS for function in b.FUNCTIONS
            for count, warmups in [(n, 0) for n in (0, 1, 12, 17, 65, ITERATIONS)] + [(ITERATIONS, 3)]]


def jobs():
    rng = random.Random(b.arena.SEED)
    cells = [(function, mode) for function in FUNCTIONS for mode in MODES]
    first_variants = list(REFS) * (len(cells) // len(REFS))
    rng.shuffle(first_variants)
    first_order = dict(zip(cells, first_variants, strict=True))
    for round_id in range(ROUNDS):
        order = cells.copy()
        rng.shuffle(order)
        for function, mode in order:
            variants = sorted(REFS, key=lambda variant: variant != first_order[function, mode])
            if round_id % 2:
                variants.reverse()
            for variant in variants:
                yield round_id, function, mode, variant


def assert_unchanged(dest, record, tools):
    if b.control.state() != record['harness'] or b.control.tool_pins(tools) != record['tools']:
        raise AssertionError('Harness or tool drift')
    for variant, expected in record['snapshots'].items():
        root = source(dest, variant)
        if (b.control.pins(root) != expected['sources'] or
                b.arena.sha((root.parent / 'source.tar').read_bytes()) != expected['archive_sha256']):
            raise AssertionError('Snapshot drift: ' + variant)
    if artifact_pins(dest) != record['artifacts']:
        raise AssertionError('Direct Wasm artifact drift')


def prepare(dest, tools, harness):
    archived = snapshots(dest)
    shared = shared_pins(archived)
    record = {'format': FORMAT, 'harness': harness, 'snapshots': archived,
              'unchanged_workload_and_support': shared, 'tools': b.control.tool_pins(tools),
              'node_flags': b.arena.NODE_FLAGS, 'iterations': ITERATIONS, 'variants': REFS,
              'commands': {}, 'audit': {}, 'checks': []}
    for variant in REFS:
        root = source(dest, variant)
        audit = [sys.executable, '-I', '-S', '-B', '-c',
                 'import sys; sys.path.insert(0,sys.argv[1]); import json;'
                 'from benchmark_borrowing import audit_read_kernel, ROOT, PROGRAM;'
                 'from conformance import checked; print(json.dumps(audit_read_kernel(checked(ROOT/PROGRAM))))',
                 str(root)]
        build = b.build_commands(dest / variant)['direct']
        record['commands'][variant] = {'build': build, 'audit': audit}
        record['audit'][variant] = json.loads(b.arena.command(audit).stdout)
        b.arena.command(build)
    record['artifacts'] = artifact_pins(dest)
    with (dest / 'preflight-checks.jsonl').open('x') as partial:
        for variant, function, count, warmups in oracle_jobs():
            checked = b.execute(dest / variant, 'direct', function, count, warmups, 1, False, tools)
            row = {'variant': variant, 'function': function, 'iterations': count,
                   'warmups': warmups, **checked}
            partial.write(json.dumps(row) + '\n')
            partial.flush()
            record['checks'].append(row)
    assert_unchanged(dest, record, tools)
    write(dest / 'verification.json', record)
    return record


def summaries(samples):
    actual = [(s['round'], s['function'], s['mode'], s['variant']) for s in samples]
    if actual != list(jobs()):
        raise AssertionError('Missing, duplicate or reordered paired samples')
    result = []
    for function in FUNCTIONS:
        for mode in MODES:
            selected = [s for s in samples if (s['function'], s['mode']) == (function, mode)]
            for metric in METRICS:
                per_variant = {variant: b.arena.stats([s['metrics'][metric] for s in selected
                                                       if s['variant'] == variant]) for variant in REFS}
                result.append({'function': function, 'mode': mode, 'metric': metric, **per_variant,
                               **b.control.paired_summary(selected, 'baseline', 'candidate', metric)})
    return result


def render(record):
    lines = ['# Direct Wasm borrowing A/B (#35)', '',
             f"Baseline `{REFS['baseline']}`; candidate `{REFS['candidate']}`.", '',
             'Three adjacent same-runner pairs per workload/mode at 10,000 read iterations. '
             'Guest time includes construction, checks, cleanup and marker callbacks; the construction control '
             'skips reads and is reported raw, never subtracted. First/fourth use zero/three checked warmups '
             'in a fresh process and instance. Wasm compilation, instantiation and whole-process time are separate.', '',
             '| Function | Call | Metric | Baseline ms | Candidate ms | Paired Δ ms | Paired ratio |',
             '| --- | --- | --- | ---: | ---: | ---: | ---: |']
    interval = b.control.interval
    for row in record['summaries']:
        ratio = interval(row['ratio']) if row['ratio'] is not None else 'undefined (zero baseline)'
        lines.append(f"| {row['function']} | {row['mode']} | {row['metric']} | {interval(row['baseline'])} | "
                     f"{interval(row['candidate'])} | {interval(row['delta_ms'])} | {ratio} |")
    lines += ['', 'Values are median [observed min–max], not confidence intervals. Δ is candidate minus '
              'baseline, and ratio is candidate / baseline. This is one hosted-runner observation, not an '
              'isolated read-phase or universal speedup claim. RSS and other engines are out of scope. '
              'Inspect raw receipts for oracle checks, exact pins, runner conditions and full-precision samples.', '']
    return '\n'.join(lines)


def measure(dest, tools):
    record = json.loads((dest / 'verification.json').read_text())
    checked_jobs = [(row['variant'], row['function'], row['iterations'], row['warmups'])
                    for row in record['checks']]
    if (record['format'] != FORMAT or record['variants'] != REFS or record['iterations'] != ITERATIONS or
            tuple(record['node_flags']) != tuple(b.arena.NODE_FLAGS) or checked_jobs != oracle_jobs()):
        raise AssertionError('Incomplete or incompatible borrowing preflight')
    assert_unchanged(dest, record, tools)
    record.update(rounds=ROUNDS, seed=b.arena.SEED, samples=[], host_conditions={'before_timing': b.host_snapshot()})
    with (dest / 'samples.jsonl').open('x') as partial:
        for round_id, function, mode, variant in jobs():
            result = b.execute(dest / variant, 'direct', function, ITERATIONS, MODES[mode], 1, True, tools)
            metrics = {key: result['metadata'][key] for key in ('compile_ms', 'instantiate_ms')}
            metrics.update(guest_ms=result['records'][-1]['guest_ms'], process_ms=result['process_ms'])
            sample = {'round': round_id, 'function': function, 'mode': mode, 'variant': variant,
                      'metrics': metrics, **result}
            partial.write(json.dumps(sample) + '\n')
            partial.flush()
            record['samples'].append(sample)
    record['host_conditions']['after_timing'] = b.host_snapshot()
    assert_unchanged(dest, record, tools)
    record['post_hashes_verified'] = True
    record['summaries'] = summaries(record['samples'])
    write(dest / 'raw.json', record)
    (dest / 'borrowing-ab-report.md').write_text(render(record))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase', choices=('verify', 'measure'))
    parser.add_argument('--output-dir', type=Path, required=True)
    args = parser.parse_args(argv)
    dest = args.output_dir.resolve()
    harness = b.control.state()
    node = shutil.which('node')
    if harness['dirty'] or not node:
        parser.error('A clean committed harness and Node are required')
    tools = {'node': node, 'python': sys.executable}
    if args.phase == 'verify':
        prepare(dest, tools, harness)
        print('Both Direct Wasm artifacts passed the complete borrowing oracle without clocks.')
    else:
        measure(dest, tools)
        print('Three paired borrowing rounds completed.')


if __name__ == '__main__':
    main()
