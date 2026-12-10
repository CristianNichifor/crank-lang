"""Time Zig reference-port builds by optimize mode and cache state.

Build time only: the Debug row uses the self-hosted backend and linker and its
binaries are never timed at runtime or compared with release runtimes.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import time

ROOT = Path(__file__).resolve().parent.parent
# The ReleaseSafe flags match benchmark_programs.py and benchmark_config_arena.py.
PORTS = {
    'expressions': ('benchmarks/programs/expressions/main.zig', ['-lc']),
    'packets': ('benchmarks/programs/packets/main.zig', []),
    'config-arena': ('benchmarks/config-arena/main.zig', []),
}
MODES = {
    'ReleaseSafe (harness)': ['-O', 'ReleaseSafe'],
    'ReleaseFast': ['-O', 'ReleaseFast'],
    'Debug, self-hosted (-fno-llvm -fno-lld)': ['-O', 'Debug', '-fno-llvm', '-fno-lld'],
}
STATES = ('cold', 'warm', 'edit')


def build(zig, source, flags, cache, out):
    env = {**os.environ, 'ZIG_GLOBAL_CACHE_DIR': str(cache / 'global'),
           'ZIG_LOCAL_CACHE_DIR': str(cache / 'local')}
    start = time.perf_counter_ns()
    run = subprocess.run([zig, 'build-exe', *flags, str(source), '-femit-bin=' + str(out)],
                         cwd=source.parent, env=env, capture_output=True, timeout=600)
    elapsed = (time.perf_counter_ns() - start) / 1e6
    if run.returncode:
        raise RuntimeError(run.stderr.decode(errors='replace')[-2000:])
    return elapsed


def measure(zig, port, mode, dest, cold_samples, warm_samples):
    """cold: empty caches; warm: identical rerun (full cache hit);
    edit: source comment changed, so the root module is rebuilt while
    compiler_rt and libc stay cached."""
    relative, extra = PORTS[port]
    flags = [*MODES[mode], *extra]
    samples = {state: [] for state in STATES}
    for round_id in range(cold_samples):
        work = dest / f'{port}-{list(MODES).index(mode)}-{round_id}'
        shutil.rmtree(work, ignore_errors=True)
        (work / 'src').mkdir(parents=True)
        source = work / 'src/main.zig'
        text = (ROOT / relative).read_text()
        source.write_text(text)
        out = work / 'program'
        samples['cold'].append(build(zig, source, flags, work / 'cache', out))
        for i in range(warm_samples):
            samples['warm'].append(build(zig, source, flags, work / 'cache', out))
        for i in range(warm_samples):
            source.write_text(text + f'\n// edit {round_id}.{i}\n')
            samples['edit'].append(build(zig, source, flags, work / 'cache', out))
        size = out.stat().st_size
        shutil.rmtree(work)
    return {state: {'median_ms': statistics.median(v), 'min_ms': min(v), 'max_ms': max(v),
                    'samples_ms': v} for state, v in samples.items()} | {'binary_bytes': size}


def render(report):
    lines = ['## Zig build time (build only)', '',
             f'Zig {report["zig_version"]}; {report["cold_samples"]} cold rounds, each followed by '
             f'{report["warm_samples"]} warm and {report["warm_samples"]} edit rebuilds. '
             'cold = empty caches; warm = identical rerun (cache hit); edit = source comment changed '
             '(root module rebuilt, compiler_rt/libc cached). '
             'Debug binaries are never run: do not compare them with release runtimes.', '',
             '| Port | Mode | Cold ms | Warm ms | Edit ms | Binary bytes |',
             '| --- | --- | ---: | ---: | ---: | ---: |']
    for port, modes in report['ports'].items():
        for mode, item in modes.items():
            if 'error' in item:
                lines.append(f'| {port} | {mode} | failed: {item["error"].splitlines()[-1][:120]} | | | |')
                continue
            cells = [f'{item[s]["median_ms"]:.0f} [{item[s]["min_ms"]:.0f}–{item[s]["max_ms"]:.0f}]'
                     for s in STATES]
            lines.append(f'| {port} | {mode} | ' + ' | '.join(cells) + f' | {item["binary_bytes"]} |')
    return '\n'.join(lines) + '\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--cold-samples', type=int, default=1)
    parser.add_argument('--warm-samples', type=int, default=2)
    args = parser.parse_args()
    zig = shutil.which('zig')
    if not zig:
        raise SystemExit('zig is required')
    dest = args.output.resolve()
    dest.mkdir(parents=True, exist_ok=True)
    report = {'zig_version': subprocess.run([zig, 'version'], capture_output=True, text=True).stdout.strip(),
              'cold_samples': args.cold_samples, 'warm_samples': args.warm_samples,
              'commands': {m: f'zig build-exe {" ".join(f)} [-lc for expressions] main.zig' for m, f in MODES.items()},
              'ports': {}}
    for port in PORTS:
        report['ports'][port] = {}
        for mode in MODES:
            try:
                report['ports'][port][mode] = measure(zig, port, mode, dest / 'work',
                                                      args.cold_samples, args.warm_samples)
            except RuntimeError as error:
                report['ports'][port][mode] = {'error': str(error)}
            # Written after every mode so a step timeout keeps finished rows.
            (dest / 'zig-build-times.json').write_text(json.dumps(report, indent=2) + '\n')
            (dest / 'zig-build-times.md').write_text(render(report))
            print(f'{port} / {mode} done', flush=True)
    shutil.rmtree(dest / 'work', ignore_errors=True)
    print(render(report))


if __name__ == '__main__':
    main()
