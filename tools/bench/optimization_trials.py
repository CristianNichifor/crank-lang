"""Paired release builds on the large inputs of the standard program suite."""
import argparse
from dataclasses import replace
import math
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import tempfile

from tools.bench import benchmark_programs as programs

WORKFLOW = '.github/workflows/paired-optimization.yml'
ARMS = ('base', 'candidate')
EDGES = {'config-check': ('duplicates', 'truncated-pair'),
         'log-summary': ('reasons', 'long-lines'),
         'group-by': ('bounds', 'missing-comma')}


def scope_for(paths):
    """The workflow and manual runs exercise every cell once."""
    if WORKFLOW in paths:
        return 'all'
    config = any(Path(path).parent.as_posix() == 'applications/config_check' and path.endswith('.crk')
                 for path in paths)
    direct = any(path.startswith('crank_lang/backends/direct_wasm/') for path in paths)
    if not (config or direct):
        raise ValueError('no application trial matches the change')
    if config and direct:
        return 'all'
    return 'config' if config else 'direct'


def engines(scope):
    selected = {'config-check': ('direct-wasm',) if scope == 'direct' else ('unified-release', *programs.WASM)}
    if scope != 'config':
        selected.update({'log-summary': ('direct-wasm',), 'group-by': ('direct-wasm',)})
    return selected


def build(tree, dest, workload, engine):
    source = programs.source_path(workload).relative_to(programs.ROOT)
    flags = ['--target', 'wasm' if engine in programs.WASM else 'native', '--release']
    if engine == 'direct-wasm':
        flags += ['--wasm-backend', 'direct']
    args = [sys.executable, 'crank', 'build', str(source), *flags, '-o', str(dest / engine)]
    (dest / engine).mkdir(parents=True, exist_ok=True)
    subprocess.run(args, cwd=tree, check=True, timeout=180)
    return {'command': args, **programs.artifact_inventory(dest, [engine])[engine]}


def trial(workload, engine, cases, dirs, tools):
    """One validation run per input, followed by alternating timed pairs."""
    metric = 'guest_ms' if engine in programs.WASM else 'process_ms'
    rounds = 10 if engine in programs.WASM else 20
    seed = f'{programs.SEED}/{workload}/large/{engine}'
    checks = {}
    # execute verifies exit status and exact output on every invocation, and
    # bytes consumed for Wasm. Both revisions use the same Node driver.
    for name in (*EDGES[workload], 'large'):
        checks[name] = {arm: programs.execute(dirs[arm], engine, cases[name], tools)[0] for arm in ARMS}
    samples = {arm: [] for arm in ARMS}
    orders = list(programs.round_orders(ARMS, rounds, seed))
    for order in orders:
        for arm in order:
            _, metrics = programs.execute(dirs[arm], engine, cases['large'], tools)
            value = metrics[metric]
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f'{workload}/{engine}/{arm}: invalid {metric} {value}')
            samples[arm].append(value)
    return {'metric': metric, 'checks': checks, 'orders': orders, 'samples_ms': samples, 'seed': seed,
            **programs.paired(samples['base'], samples['candidate'], seed)}


def summary(report):
    lines = ['## Paired application trials', '',
             f"Base `{report['base_sha']}` and candidate `{report['host']['git_head']}`.",
             '', 'Large inputs on one host. Each pair uses the same bytes and reverses the previous order. '
             'Native timing includes process startup. Guest timing excludes Node startup, compilation and '
             'instantiation. Every invocation must match the shared oracle.', '',
             'Ratios below one favor the candidate. The interval resamples whole pairs on this runner. '
             'Timing alone does not determine success.', '',
             '| Program | Engine | Metric | Base median ms | Candidate median ms | Median candidate/base | '
             '95% interval | Faster pairs |', '|---|---|---|---:|---:|---:|---:|---:|']
    for name, result in report['workloads'].items():
        for key, cell in result['engines'].items():
            before, after = (statistics.median(cell['samples_ms'][arm]) for arm in ARMS)
            low, high = cell['interval95']
            lines.append(f"| {name} | {key} | {cell['metric']} | {before:.3f} | {after:.3f} | "
                         f"{cell['median_ratio']:.3f} | {low:.3f}–{high:.3f} | "
                         f"{cell['candidate_faster_rounds']}/{len(cell['ratios'])} |")
    if not report['complete']:
        lines.extend(['', '**Incomplete.** See the failed step and partial JSON.'])
    return '\n'.join(lines) + '\n'


def revision(tree):
    return subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=tree, text=True).strip()


def run(base, scope, output):
    output.mkdir(parents=True, exist_ok=True)
    # system_info records the tools actually used. No reference ports are built.
    names = ('node',) if scope == 'direct' else ('node', 'clang', 'wasm-ld')
    tools = {name: shutil.which(name) for name in names}
    if not all(tools.values()):
        raise RuntimeError(f'missing tool in {tools}')
    report = {'schema': 'crank.optimization-trials.v1', 'scope': scope, 'base_sha': revision(base),
              'host': programs.system_info({**tools, 'zig': None}), 'complete': False, 'workloads': {}}
    trees = {'base': base, 'candidate': programs.ROOT}
    try:
        with tempfile.TemporaryDirectory() as work:
            for name, keys in engines(scope).items():
                dirs = {arm: Path(work) / arm / name for arm in ARMS}
                cases = {case.name: replace(case, stderr=case.stderr or b'')
                         for case in programs.GENERATORS[name]() if case.name in (*EDGES[name], 'large')}
                record = {'inputs': {key: case.metadata() for key, case in cases.items()}, 'engines': {}}
                report['workloads'][name] = record
                for engine in keys:
                    print(f'{name} / {engine}', flush=True)
                    builds = {arm: build(trees[arm], dirs[arm], name, engine) for arm in ARMS}
                    record['engines'][engine] = {'builds': builds, **trial(name, engine, cases, dirs, tools)}
        report['complete'] = True
    finally:
        programs.write_json(output / 'paired.json', report)
        (output / 'summary.md').write_text(summary(report), encoding='utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', required=True, type=Path)
    parser.add_argument('--print-scope', action='store_true', help='select affected cells from the Git diff')
    parser.add_argument('--scope', choices=('all', 'config', 'direct'), default='all')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if args.print_scope:
        paths = subprocess.check_output(['git', 'diff', '--name-only', '--no-renames', revision(args.base), 'HEAD'],
                                        cwd=programs.ROOT, text=True)
        print(scope_for(paths.splitlines()))
    elif args.output:
        run(args.base.resolve(), args.scope, args.output)
    else:
        parser.error('--output is required when measuring')


if __name__ == '__main__':
    main()
