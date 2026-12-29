"""Paired release builds on shared inputs from the standard program suite."""
import argparse
from dataclasses import replace
from itertools import combinations
import math
import os
import platform
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import tempfile

from tools.bench import benchmark_programs as programs

WORKFLOW = '.github/workflows/paired-optimization.yml'
HARNESS = (WORKFLOW, 'tools/bench/optimization_trials.py', 'tests/test_optimization_trials.py')
ARMS = ('base', 'candidate')
NBODY_PATHS = ('benchmarks/programs/nbody/main.crk', 'crank_lang/backends/c/backend.py')
SORT_PATHS = ('benchmarks/programs/sort/main.crk', 'core/parse.crk')
CROSS_PROGRAMS = ('group-by', 'binary-trees', 'hash-mix')
CROSS_HOST = (*CROSS_PROGRAMS, 'log-summary', 'split-once', 'sort', 'nbody')
CROSS_PATHS = tuple(f'benchmarks/programs/{name}/main.crk' for name in CROSS_PROGRAMS)
DIGIT_PATHS = ('examples/expression-evaluator.crk', CROSS_PATHS[0])
KV_WINDOW = 1152 * 1024  # applications/kv/store.crk
KV_HEADER = 16  # applications/kv/log/record.crk
KV_WINDOW_CASES = ('window-retained', 'window-slid')
KV_FAULTS = ('minor_page_faults', 'major_page_faults')
KV_PATHS = ('applications/kv/commands.crk', 'applications/kv/main.crk', 'applications/kv/store.crk',
            'applications/kv/log/record.crk', 'applications/kv/log/checksum.crk')
SCAN_PATHS = ('tests/test_c_byte_sum.py', 'runtime/c/c_runtime.h', 'core/bytes.crk', 'examples/word-count.crk', 'applications/log_summary/entry.crk',
              'applications/log_summary/main.crk', 'benchmarks/programs/split-once/main.crk')
PACKET_PATH = 'examples/packet-report.crk'
NATIVE_REFERENCES = ('nbody', 'split-once')
GROUPS = ('config', 'direct', 'nbody', 'kv', 'scan', 'sort', 'cross', 'packets')
SCOPES = ('all', *('+'.join(parts) for n in range(1, len(GROUPS)) for parts in combinations(GROUPS, n)))
BATCH_STOPPED = b'kv: the batch stopped there; what came before that line is kept\n'
KV_ERRORS = {
    'missing': b''.join(b'kv: line %d: no such key\n' % line for line in (2, 3, 5)),
    'bad-line': b'kv: line 3: a line is: get KEY, set KEY VALUE or delete KEY\n' + BATCH_STOPPED,
    'bad-key': b'kv: line 1: a key is 1 to 255 bytes of UTF-8 without spaces and control characters\n' + BATCH_STOPPED,
}
INVALID_DIGITS = {'below-zero': b'/', 'above-nine': b':', 'nul-digit': b'\0', 'high-digit': b'\xff'}
I32_FAILURES = {
    'sub-underflow': b'-2147483647-2+1',
    'sum-underflow': b'-2147483647-1\n-1',
    'wide-product': b'65536*65536',
    'negative-wide-product': b'-65536*65536',
}
SORT_FAILURES = {
    'negative-zero': b'-0\n', 'ten-signed': b'+123456789\n',
    'four-below-zero': b'000/\n', 'four-above-nine': b'000:\n',
    'four-high': b'1\n12\xb34\n0\n', 'eight-high': b'1234567\xb8\n',
    'nine-space': b'1234 6789\n', 'leading-zero-excess': b'00000000000\n',
}
HIGH_BLANKS = {f'high-{name}': value | 128 for name, value in
               [('tab', 9), ('lf', 10), ('cr', 13), ('space', 32)]}
EDGES = {'config-check': ('duplicates', 'truncated-pair', 'changed-control', *HIGH_BLANKS, 'small', 'medium'),
         'packets': ('empty', 'zero-length', 'max-length', 'short-header', 'unknown-tag', 'partial-payload',
                     'missing-checksum', 'bad-checksum', 'small', 'medium'),
         'sort': ('empty', 'one', 'bounds', 'no-final-newline', 'leading-zeros', 'blank-line', 'too-large',
                  'too-many-digits', 'carriage-return', 'sign', 'space', 'letter', *INVALID_DIGITS,
                  *SORT_FAILURES, 'small', 'medium'),
         'expressions': ('empty', 'minimum', 'literal-overflow', 'sum-overflow', 'missing-operand',
                         'add-overflow', 'mul-overflow', 'unary-overflow', *I32_FAILURES,
                         *INVALID_DIGITS, 'small', 'medium'),
         'log-summary': ('empty', 'blank-lines', 'one', 'no-final-newline', 'carriage-return', 'bounds', 'ties',
                         'reasons', 'long-lines', 'long-name', 'wide-blanks', 'service-lanes', 'small', 'medium'),
         'word-count': ('empty', 'blank', 'tiny', 'edges', 'non-ascii', 'control', 'delete', 'vertical-tab',
                        'form-feed', 'word-boundaries', 'invalid-lane', 'invalid-tail', 'invalid-tail-15', 'small', 'medium'),
         'group-by': ('empty', 'tiny', 'bounds', 'no-final-newline', 'blank-line', 'missing-comma', 'extra-comma',
                      'empty-key', 'empty-value', 'long-key', 'upper-key', 'carriage-return', 'too-large',
                      'too-many-digits', *INVALID_DIGITS, 'small', 'medium'),
         'split-once': ('empty', 'edges', 'trailing-newline', 'short-tails', 'wide-sums', 'small', 'medium'),
         'kv': ('empty', 'no-final-newline', 'missing', 'bad-line', 'bad-key', 'longest-value', 'small', 'medium'),
         'hash-mix': ('tiny', 'zero', 'empty-input', 'only-newline', 'sign', 'space',
                      'two-newlines', 'too-many-digits', 'too-large', 'small', 'medium'),
         'binary-trees': ('tiny', 'odd', 'no-newline', 'empty-input', 'only-newline', 'sign', 'space',
                          'two-newlines', 'too-many-digits', 'too-large', 'too-small', 'small', 'medium'),
         'nbody': ('zero', 'tiny', 'no-newline', 'empty-input', 'only-newline', 'sign', 'space',
                   'two-newlines', 'too-many-digits', 'too-large', 'small', 'medium')}


def scope_for(paths):
    """The workflow and manual runs exercise every cell once."""
    if any(path in HARNESS for path in paths):
        return 'all'
    config = any(Path(path).parent.as_posix() == 'applications/config_check' and path.endswith('.crk')
                 for path in paths)
    emitter = any(path.startswith('crank_lang/backends/direct_wasm/') for path in paths)
    direct = emitter or any(path in DIGIT_PATHS for path in paths)
    scan = any(path in SCAN_PATHS for path in paths)
    cross = scan or emitter or any(path in CROSS_PATHS or path == 'crank_lang/backends/c/backend.py' for path in paths)
    nbody = any(path in NBODY_PATHS for path in paths)
    affected = {'config': config, 'direct': direct, 'nbody': nbody, 'kv': any(path in KV_PATHS for path in paths),
                'scan': scan,
                'sort': any(path in SORT_PATHS for path in paths), 'cross': cross, 'packets': PACKET_PATH in paths}
    scopes = [name for name in GROUPS if affected[name]]
    if not scopes:
        raise ValueError('no application trial matches the change')
    return 'all' if len(scopes) == len(GROUPS) else '+'.join(scopes)


def engines(scope):
    selected = {}
    if scope == 'all' or 'direct' in scope:
        for name in ('config-check', 'log-summary', 'group-by', 'split-once', 'word-count', 'kv', 'sort', 'expressions'):
            selected[name] = ('direct-wasm',)
    if scope == 'all' or 'config' in scope:
        selected['config-check'] = ('unified-release', *programs.WASM)
    if scope == 'all' or 'nbody' in scope:
        selected['nbody'] = ('unified-release',)
    if scope == 'all' or 'kv' in scope:
        selected['kv'] = ('unified-release', *programs.WASM)
    if scope == 'all' or 'scan' in scope:
        for name in ('word-count', 'log-summary', 'split-once'):
            selected[name] = ('unified-release', *programs.WASM)
    if scope == 'all' or 'sort' in scope:
        selected['sort'] = ('unified-release', *programs.WASM)
    if scope == 'all' or 'cross' in scope:
        for name in CROSS_HOST:
            selected[name] = ('unified-release', *programs.WASM)
    if scope == 'all' or 'packets' in scope:
        selected['packets'] = ('unified-release', *programs.WASM)
    return selected


def focused_cases(workload, repeats=8192):
    """Paired inputs that separate repeated scans from their near misses."""
    if workload == 'config-check':
        # The scalar prefix takes two bytes. Each subsequent eight-byte
        # block contains both CRLF and indentation. The control changes only
        # the last byte in alternate blocks, keeping length and LF count.
        block = b'\r\n\t     '
        prefix = b'  ' + (block * 2) * (8 * repeats)
        alternate = b'  ' + (block + block[:-1] + b'\t') * (8 * repeats)
        # Keep every report on one line after a long, multibyte prefix.
        fields = b''.join(b',"u%d":0' % n for n in range(100))
        document = b'{"name":"caf\xc3\xa9","port":1,"limits":{"memory":1}' + b' ' * (16 * repeats) + fields + b'}'
        yield programs.config_case('repeat-block', prefix + programs.CONFIG_GOOD)
        yield programs.config_case('changing-block', alternate + programs.CONFIG_GOOD)
        yield programs.config_case('same-line-errors', document)
        return
    if workload == 'sort':
        # Keep every radix pass and the digest identical. Only the number of
        # input digits changes, including 0 and 9 at both valid boundaries.
        short = programs.sort_case('one-digit', [9, 0, 4, 9] * (4 * repeats))
        yield short
        middle = b'0009\n00000\n000004\n0000009\n'
        yield replace(short, name='four-to-seven-digits', data=middle * (4 * repeats))
        padded = b'0000000009\n0000000000\n0000000004\n0000000009\n'
        yield replace(short, name='ten-digits', data=padded * (4 * repeats))
        return
    if workload == 'expressions':
        # Equal byte count, operators and values. Substitute blanks for all
        # but one digit per operand to exercise the parser's non-digit path.
        for name, fill in [('ten-digits', b'0'), ('padded-digit', b' ')]:
            line = fill * 9 + b'9-' + fill * 9 + b'0\n'
            yield programs.Case(name, line * repeats, f'{repeats} {9 * repeats}\n'.encode())
        # Each five-line group reaches n, 0, -n-1, -1, 0. Match widths and
        # operations while exercising both exact signed bounds in one case.
        for name, number in [('i32-limits', 2147483647), ('i32-interior', 1000000000)]:
            group = b'%d\n-%d\n-%d-1\n%d\n1\n' % ((number,) * 4)
            yield programs.Case(name, group * repeats, f'{5 * repeats} 0\n'.encode())
        return
    if workload == 'split-once':
        # Move the first separator across the same octets. Total bytes
        # checksummed per record are identical even for binary input.
        body = b'x' * 31 + b'\xff'
        for name, line in [('first-byte', b'=' + body), ('last-byte', body + b'=')]:
            yield programs.split_once_case(name, b'\n'.join([line] * (4 * repeats)))
        # No '=' means neither checksum runs. Move only the first LF in
        # each pair across the eight-byte search boundary. The two scans
        # (LF and '=') share the same total byte count and record count.
        for name, widths in [('miss-8', (8, 8)), ('miss-7-9', (7, 9))]:
            block = b'\n'.join(b'x' * width for width in widths)
            yield programs.split_once_case(name, b'\n'.join([block] * repeats))
        # Replace the last '=' with a non-match. Both scans still visit
        # the last byte, but a miss skips the two checksums. Then replace
        # three out of four LFs to reduce iterator steps at fixed size.
        miss = body + b'x'
        for name, joiner in [('miss-33', b'\n'), ('miss-135', b'x')]:
            block = joiner.join([miss] * 4)
            yield programs.split_once_case(name, b'\n'.join([block] * repeats))
        return
    if workload not in ('word-count', 'group-by', 'kv', 'log-summary'):
        return
    # Repeated lookups read equal bytes from distinct offsets. Each length
    # has two keys differing only in the last byte. Seven and seventeen
    # straddle the two-word path. Group-by rejects keys longer than 16.
    def keys(lengths):
        return [b'x' * (n - 1) + last for n in lengths for last in (b'a', b'b')]

    hot = keys((8, 9, 15, 16))
    outside = keys((7, 17))
    if workload == 'word-count':
        # Match distinct counts, repetition counts and total input bytes.
        controls = outside + [b'y' + key[1:] for key in outside]
        yield programs.word_count_case('keys-8-16', (b' '.join(hot) + b'\n') * (4 * repeats))
        yield programs.word_count_case('keys-7-17', (b' '.join(controls) + b'\n') * (4 * repeats))
    elif workload == 'group-by':
        rows = [(key, n) for n, key in enumerate(hot + keys((7,)), 1)]
        yield programs.group_by_case('key-boundaries', rows * (2 * repeats))
        # Vary only the width of the value. Keep key order, grouping, and
        # all totals fixed across both decimal scans.
        group = [(b'a', 9), (b'bb', 0), (b'a', 4), (b'bb', 9)]
        short = programs.group_by_case('one-digit', group * (4 * repeats))
        yield short
        padded = b''.join(b'%s,%010d\n' % row for row in group)
        yield replace(short, name='ten-digits', data=padded * (4 * repeats))
    elif workload == 'log-summary':
        lines = b''.join(b'2026-12-12T13:37:00Z INFO ' + key + b' 1 x\n' for key in hot + outside)
        yield programs.log_case('key-boundaries', lines * repeats)
    elif workload == 'kv':
        held = {key: key for key in hot + outside}
        script = b''.join(b'get ' + key + b'\n' for key in held)
        yield programs.kv_case('key-boundaries', held, script * repeats)
        # Both batches restore each key before the next round and read back
        # the same values. A tombstone and an empty overwrite occupy exactly
        # the same log space, so both arms cross the same flush boundaries.
        restore = b''.join(b'set ' + key + b' ' + value + b'\n' for key, value in held.items())
        for name, operation in [('delete-restore', b'delete %s\n'), ('overwrite-restore', b'set %s \n')]:
            changes = b''.join(operation % key for key in held)
            yield programs.kv_case(name, held, (changes + restore) * repeats + script)


def compact_cases(count=4096):
    """Same live data and stale prefix, with one run or one run per key."""
    oracle = programs.kv_oracle
    rows = [(b'k%06d' % i, b'value-%06d' % i) for i in range(count)]
    expected = oracle.store(dict(rows))
    # Even the adjacent case must replace the input to pass the byte oracle.
    prefix = (oracle.record(rows[0][0], b'old') + oracle.record(b'gone', b'old')
              + oracle.record(b'gone', deleted=True))
    for label, order in (('adjacent', rows), ('disordered', reversed(rows))):
        initial = oracle.MAGIC + prefix + b''.join(oracle.record(*row) for row in order)
        yield programs.Case('compact-' + label, b'', b'', args=(programs.KV_STORE, 'compact'),
                            files=((programs.KV_STORE, initial),), stderr=b'',
                            final_files=((programs.KV_STORE, expected),))


def trial_cases(workload):
    cases = {}
    for case in programs.GENERATORS[workload]():
        if case.name not in (*EDGES[workload], 'large'):
            continue
        stderr = case.stderr or b''
        if workload == 'kv':
            if not case.files or case.final_files is None or case.args != (programs.KV_STORE, 'batch'):
                raise ValueError(f'kv/{case.name}: missing batch file contract')
            stderr = KV_ERRORS.get(case.name, b'')
        cases[case.name] = replace(case, stderr=stderr)
    # Keep tail misses and invalid bytes close to complete words in the
    # untimed checks. Use both revisions' standard input sizes for timings.
    if workload in ('sort', 'expressions', 'group-by'):
        prefix = {'sort': b'0\n000000009', 'expressions': b'0\n9+', 'group-by': b'b,0\na,000000009'}[workload]
        suffix = b'\nb,1\n' if workload == 'group-by' else b'\n1\n'
        for name, byte in INVALID_DIGITS.items():
            cases[name] = programs.Case(name, prefix + byte + suffix, b'error\n', 1, stderr=b'')
        failures = {'expressions': I32_FAILURES, 'sort': SORT_FAILURES}.get(workload, {})
        for name, data in failures.items():
            cases[name] = programs.Case(name, data, b'error\n', 1, stderr=b'')
    elif workload == 'split-once':
        lines = [b'x' * n + suffix for n in range(7, 24) for suffix in (b'', b'=', b'=b=')]
        cases['short-tails'] = replace(programs.split_once_case('short-tails', b'\n'.join(lines)), stderr=b'')
        data = b'\xff' * 257 + b'=a=\x00\n' + b'\xff' * 513 + b'=\xff\n'
        cases['wide-sums'] = replace(programs.split_once_case('wide-sums', data), stderr=b'')
    elif workload == 'word-count':
        cases['invalid-tail-15'] = programs.Case('invalid-tail-15', b'abcdefghijklmno\x7f', b'error\n', 1, stderr=b'')
    elif workload == 'log-summary':
        lines = [b'2026-12-12T13:37:00Z INFO ' + b'x' * n + suffix + b' 1 x\n'
                 for n in range(7, 17) for suffix in (b'', b'\x7f', b'\xff')]
        cases['service-lanes'] = replace(programs.log_case('service-lanes', b''.join(lines)), stderr=b'')
    elif workload == 'config-check':
        # The last byte changes from a valid blank to an illegal control.
        data = b'  ' + b'\r\n\t     ' * 3 + b'\r\n\t    \x0b' + programs.CONFIG_GOOD
        cases['changed-control'] = programs.config_case('changed-control', data)
        for name, byte in HIGH_BLANKS.items():
            # The second word starts with an illegal high-bit alias of a
            # blank. Masking to seven bits alone would accept the document.
            data = b'\n' * 10 + bytes([byte]) + b' ' * 15 + programs.CONFIG_GOOD
            cases[name] = programs.config_case(name, data)
    return cases


# The control runs only in its own build process. The general index-test
# table has already captured 0x54 by value. Only the special less-than-one
# case in _fold consults the module constant at run time.
WITHOUT_LT_ONE = """
from crank_lang.backends.direct_wasm import wasm_tidy
if wasm_tidy._INDEX_TESTS.get(wasm_tidy._I64_LT_U) != 0x49:
    raise RuntimeError("review the word-count fold control")
wasm_tidy._I64_LT_U = None
import crank
crank.run()
"""


def build(tree, dest, workload, engine, *, without_lt_one=False):
    source = programs.source_path(workload).relative_to(programs.ROOT)
    flags = ['--target', 'wasm' if engine in programs.WASM else 'native', '--release']
    if engine == 'direct-wasm':
        flags += ['--wasm-backend', 'direct']
    driver = ['-c', WITHOUT_LT_ONE] if without_lt_one else ['crank']
    args = [sys.executable, *driver, 'build', str(source), *flags, '-o', str(dest / engine)]
    (dest / engine).mkdir(parents=True, exist_ok=True)
    subprocess.run(args, cwd=tree, check=True, timeout=180)
    return {'command': args, **programs.artifact_inventory(dest, [engine])[engine]}


def word_fold_trial(work, output, candidate, inventory, cases, tools, focused):
    """Reuse the ordinary candidate. Build its control from the same checkout."""
    engine = 'direct-wasm'
    control = work / 'without-lt-one'
    builds = {'base': build(programs.ROOT, control, 'word-count', engine, without_lt_one=True),
              'candidate': inventory}
    dirs = {'base': control, 'candidate': candidate}
    for arm, directory in dirs.items():
        shutil.copyfile(programs.artifact(directory, engine), output / f'word-count-fold-{arm}.wasm')
    return {'builds': builds, **trial('word-count', engine, cases, dirs, tools, focused)}


def trial(workload, engine, cases, dirs, tools, focused=()):
    """One validation run per input, followed by alternating timed pairs."""
    checks = {}
    # execute verifies exit status and exact output on every invocation, and
    # bytes consumed for Wasm. Both revisions use the same Node driver.
    for name in (*EDGES[workload], *focused, 'large'):
        checks[name] = {arm: programs.execute(dirs[arm], engine, cases[name], tools)[0] for arm in ARMS}
    cell = {'checks': checks, **timings(workload, engine, cases['large'], dirs, tools)}
    # Keep large at the top level for readers of crank.optimization-trials.v1.
    cell['other_sizes'] = {size: timings(workload, engine, cases[size], dirs, tools)
                           for size in (*programs.SIZES, *focused) if size != 'large'}
    return cell


def timings(workload, engine, case, dirs, tools):
    metric = 'guest_ms' if engine in programs.WASM else 'process_ms'
    rounds = 10 if engine in programs.WASM else 20
    seed = f'{programs.SEED}/{workload}/{case.name}/{engine}'
    return paired_samples(seed, metric, rounds, case, tools, {arm: (dirs[arm], engine) for arm in ARMS})


def candidate_engine_pair(workload, directory, case, tools):
    """Alternate the two already-built candidate modules on one host and one input."""
    seed = f'{programs.SEED}/{workload}/{case.name}/direct-over-clang'
    runners = {engine: (directory, engine) for engine in ('clang-wasm', 'direct-wasm')}
    return {'reference': 'clang-wasm', 'candidate': 'direct-wasm', 'input': case.name,
            **paired_samples(seed, 'guest_ms', 10, case, tools, runners)}


def paired_samples(seed, metric, rounds, case, tools, runners):
    reference, candidate = runners
    samples = {arm: [] for arm in runners}
    orders = list(programs.round_orders(runners, rounds, seed))
    for order in orders:
        for arm in order:
            directory, engine = runners[arm]
            _, metrics = programs.execute(directory, engine, case, tools)
            value = metrics[metric]
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f'{seed}/{arm}: invalid {metric} {value}')
            samples[arm].append(value)
    return {'metric': metric, 'orders': orders, 'samples_ms': samples, 'seed': seed,
            **programs.paired(samples[reference], samples[candidate], seed)}


def summary(report):
    host = report['host']
    lines = ['## Paired application trials', '',
             f"Host {host.get('architecture', 'unknown')} on {host.get('cpu') or 'unreported CPU'}.", '',
             f"Base `{report['base_sha']}` and candidate `{report['host']['git_head']}`.",
             '', 'Matched inputs on one host. Each pair uses the same bytes and reverses the previous order. '
             'Native timing includes process startup. Guest timing excludes Node startup, compilation and '
             'instantiation. Every invocation must match the shared oracle.', '',
             'Ratios below one favor the candidate. The interval resamples whole pairs on this runner. '
             'Timing alone does not determine success.', '',
             'Named inputs isolate repeated CRLF blocks, alternating last bytes, same-line diagnostics and '
             'repeated key lookups. Split-once moves the separator between the first and last byte at fixed length. '
             'Without a separator, eight-byte lines and alternating seven- and nine-byte lines scan equal '
             'input sizes without checksumming either side. '
             'Sort compares the same values with one, four to seven and ten digits. '
             'Group-by changes the width of the values while keeping the keys and totals fixed. Expressions '
             'compare digits to blanks and exact i32 limits to interior values at the same input length. '
             'KV compares deleting and restoring keys to overwriting and restoring them at equal log sizes.', '',
             '| Program | Input | Engine | Metric | Base median ms | Candidate median ms | Median candidate/base | '
             '95% interval | Faster pairs |', '|---|---|---|---|---:|---:|---:|---:|---:|']
    for name, result in report['workloads'].items():
        for key, engine in result['engines'].items():
            for size, cell in {**engine.get('other_sizes', {}), 'large': engine}.items():
                before, after = (statistics.median(cell['samples_ms'][arm]) for arm in ARMS)
                low, high = cell['interval95']
                lines.append(f"| {name} | {size} | {key} | {cell['metric']} | {before:.3f} | {after:.3f} | "
                             f"{cell['median_ratio']:.3f} | {low:.3f}–{high:.3f} | "
                             f"{cell['candidate_faster_rounds']}/{len(cell['ratios'])} |")
    split = report['workloads'].get('split-once', {}).get('engines', {})
    contrasts = [('last-byte', 'first-byte'), ('last-byte', 'miss-33'), ('miss-33', 'miss-135')]
    inputs = {name for pair in contrasts for name in pair}
    rows = []
    for key, engine in split.items():
        sizes = engine.get('other_sizes', {})
        if not inputs.issubset(sizes):
            continue
        for arm in ARMS:
            medians = {name: statistics.median(sizes[name]['samples_ms'][arm]) for name in inputs}
            deltas = ' | '.join(f'{medians[a] - medians[b]:+.3f}' for a, b in contrasts)
            rows.append(f'| {key} | {arm} | {deltas} |')
    if rows:
        lines.extend(['', '### Split-once at equal input size', '',
                      'Differences of separate input medians in ms. Positive means the first input took longer. '
                      'Each comparison includes the whole program.', '',
                      '- Search moves the separator to the end with the same checksum payload.',
                      '- Matching the final byte adds a checksum over 32 bytes per line and updates hit counters.',
                      '- Iteration uses four times as many lines without any hits. The longer lines also '
                      'scan three extra payload bytes per group of four.', '',
                      '| Engine | Revision | Search (last-byte minus first-byte) | '
                      'Match and checksum (last-byte minus miss-33) | Iteration (miss-33 minus miss-135) |',
                      '|---|---|---:|---:|---:|', *rows])
    artifacts = []
    for name, result in report['workloads'].items():
        for key, engine in result['engines'].items():
            builds = engine.get('builds', {})
            if not all(builds.get(arm, {}).get('sha256') for arm in ARMS):
                continue
            before, after = (builds[arm] for arm in ARMS)
            status = 'identical' if before['sha256'] == after['sha256'] else 'different'
            artifacts.append(f"| {name} | {key} | {before['bytes']} | {after['bytes']} | {status} |")
    if artifacts:
        lines.extend(['', '### Executables and modules', '',
                      'Identical artifacts act as timing controls. A different digest alone does not establish a speed change.',
                      '', '| Program | Engine | Base bytes | Candidate bytes | Contents |',
                      '|---|---|---:|---:|---|', *artifacts])
    fold = report['workloads'].get('word-count', {}).get('lt_one')
    if fold:
        off, on = (fold['builds'][arm] for arm in ARMS)
        lines.extend(['', '### Word-count with and without the unsigned i64 less-than-one fold', '',
                      f"Both Direct Wasm builds use `{host['git_head']}`. The only control change disables "
                      f"the fold. Module sizes are {off['bytes']} bytes off and {on['bytes']} bytes on.", '',
                      '| Input | Off ms | On ms | Median on/off | 95% interval | Faster pairs |',
                      '|---|---:|---:|---:|---:|---:|'])
        for size, cell in {**fold['other_sizes'], 'large': fold}.items():
            before, after = (statistics.median(cell['samples_ms'][arm]) for arm in ARMS)
            low, high = cell['interval95']
            lines.append(f"| {size} | {before:.3f} | {after:.3f} | {cell['median_ratio']:.3f} | "
                         f"{low:.3f}–{high:.3f} | {cell['candidate_faster_rounds']}/{len(cell['ratios'])} |")
        if off['sha256'] == on['sha256']:
            lines.extend(['', 'The modules are identical. Timing differences measure noise.'])
    comparisons = []
    for name in CROSS_HOST:
        cells = report['workloads'].get(name, {}).get('engines', {})
        if all(engine in cells for engine in programs.WASM):
            for arm in ARMS:
                direct, clang = (statistics.median(cells[engine]['samples_ms'][arm])
                                 for engine in ('direct-wasm', 'clang-wasm'))
                comparisons.append(f'| {name} | {arm} | {direct:.3f} | {clang:.3f} | {direct / clang:.3f} |')
    if comparisons:
        lines.extend(['', '### Large Wasm inputs on this host', '',
                      'This table divides guest medians from separate engine series. Compare hosts separately.', '',
                      '| Program | Revision | Direct ms | Clang ms | Direct/Clang |',
                      '|---|---|---:|---:|---:|', *comparisons])
    pairs = []
    for name in CROSS_HOST:
        pair = report['workloads'].get(name, {}).get('candidate_engine_pair')
        if pair:
            low, high = pair['interval95']
            pairs.append(f"| {name} | {pair['median_ratio']:.3f} | {low:.3f}–{high:.3f} | "
                         f"{pair['candidate_faster_rounds']}/{len(pair['ratios'])} |")
    if pairs:
        lines.extend(['', '### Paired Wasm engines on the candidate revision', '',
                      'Each large input runs in alternating engine order on this host. '
                      'The interval resamples paired guest times. Ratios below one favor Direct Wasm.', '',
                      '| Program | Median Direct/Clang | 95% interval | Direct faster |', '|---|---:|---:|---:|',
                      *pairs])
    kv = report['workloads'].get('kv', {})
    if kv.get('peak_rss'):
        lines.extend(['', '### Native KV batch peak RSS', '',
                      'Median peak RSS and page faults from the same three alternating pairs after timing. '
                      'Linux wait4 includes startup and exit. The change is candidate minus base.', '',
                      '| Input | Base KiB | Candidate KiB | Change KiB | Base minor | Candidate minor | '
                      'Base major | Candidate major |', '|---|---:|---:|---:|---:|---:|---:|---:|'])
        for size, data in kv['peak_rss'].items():
            if 'unavailable' in data:
                lines.append(f"| {size} | unavailable | — | — | — | — | — | — |")
                continue
            before, after = (statistics.median(data['samples_kib'][arm]) for arm in ARMS)
            faults = ' | '.join(f'{statistics.median(data[key][arm]):,}' if key in data else '—'
                                for key in KV_FAULTS for arm in ARMS)
            lines.append(f'| {size} | {before:,} | {after:,} | {after - before:+,} | {faults} |')
        for size, data in kv['peak_rss'].items():
            if 'unavailable' in data:
                lines.extend(['', f"- {size} — {data['unavailable']}"])
        if all(key in kv['peak_rss'] for key in KV_WINDOW_CASES):
            kept, slid = (kv['inputs'][key]['store_bytes'] for key in KV_WINDOW_CASES)
            lines.extend(['', f'The {kept:,} and {slid:,} byte logs hold one live meter snapshot. '
                          'One extra stale byte forces the original scanner to slide at EOF. '
                          f'The retained reservation can reach {KV_WINDOW // 1024:,} KiB. '
                          'Both cases run the same batch. Peak RSS also reflects allocator and OS behavior.'])
            if 'window_peak_delta_kib' in kv:
                delta = kv['window_peak_delta_kib']
                lines.extend(['', f"Retained minus slid median peak RSS in KiB was {delta['base']:+,} "
                              f"on base and {delta['candidate']:+,} on candidate."])
    traces = dict(kv.get('compact_io_calls', {}))
    if kv.get('medium_io_calls'):
        traces['medium input'] = kv['medium_io_calls']
    for label, calls in traces.items():
        lines.extend(['', f'### Native KV {label}', '',
                      'Separate whole-process syscall counts after timing. Includes startup and failed calls.', ''])
        for arm, row in calls.items():
            lines.append(f"- {arm} — " + ', '.join(f'{key} {value}' for key, value in row.items()))
    if not report['complete']:
        lines.extend(['', '**Incomplete.** See the failed step and partial JSON.'])
    return '\n'.join(lines) + '\n'


def save_native_evidence(directory, engine, output, tools):
    output.mkdir(parents=True, exist_ok=True)
    if engine == 'unified-release':
        for name in ('module.c', 'build.json'):
            shutil.copyfile(directory / engine / name, output / name)
    with (output / 'program.asm').open('wb') as assembly:
        subprocess.run([tools['objdump'], '-d', programs.artifact(directory, engine)],
                       stdout=assembly, check=True, timeout=60)


def save_scan_modules(name, engine, dirs, output):
    if name in ('packets', *CROSS_HOST) and engine in programs.WASM:
        for arm, directory in dirs.items():
            dest = output / name / arm
            dest.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(programs.artifact(directory, engine), dest / f'{engine}.wasm')


def native_reference(workload, directory, output, cases, tools):
    """Retain the C port as an untimed assembly reference with the standard flags."""
    commands = programs.build_commands(workload, directory, {**tools, 'rustc': None, 'go': None, 'zig': None})
    (directory / 'c').mkdir(parents=True, exist_ok=True)
    subprocess.run(commands['c'], cwd=programs.ROOT, check=True, timeout=180)
    checks = {name: programs.execute(directory, 'c', case, tools)[0] for name, case in cases.items()}
    save_native_evidence(directory, 'c', output, tools)
    return {'command': commands['c'], 'checks': checks, **programs.artifact_inventory(directory, ['c'])['c']}


def kv_window_cases(window=KV_WINDOW, updates=2048):
    """Same live snapshot and batch on either side of the final header probe."""
    oracle = programs.kv_oracle
    key = b'meter/latest'
    readings = b','.join(b'%03d' % (i * 43 % 1000) for i in range(256))

    def snapshot(sequence):
        return b'%08d:' % sequence + readings

    # Leave room for one header at EOF. One more byte in the superseded
    # first value makes reach slide the exhausted window before it sees EOF.
    available = window - KV_HEADER - len(oracle.MAGIC) - len(oracle.record(key))
    count, padding = divmod(available, len(oracle.record(key, snapshot(0))))
    if count < 1:
        raise ValueError('window too small for a complete live snapshot')
    history = b''.join(oracle.record(key, snapshot(i)) for i in range(count))
    # Read the live snapshot, then overwrite the same key. The batch input
    # overlaps the scan allocation without growing the live index.
    get = b'get ' + key + b'\n'
    script = get + b''.join(b'set ' + key + b' ' + snapshot(count + i) + b'\n'
                            for i in range(updates)) + get
    for extra, name in enumerate(KV_WINDOW_CASES):
        initial = oracle.MAGIC + oracle.record(key, b'0' * (padding + extra)) + history
        status, stdout, final = oracle.effects(initial, script, 'batch')
        if status != 0:
            raise ValueError(f'{name}: snapshot batch rejected by oracle')
        yield programs.Case(name, script, stdout, args=(programs.KV_STORE, 'batch'),
                            files=((programs.KV_STORE, initial),), stderr=b'',
                            final_files=((programs.KV_STORE, final),))


def kv_peak_rss(dirs, case):
    """Measure separate native processes with fresh store files on both revisions."""
    from tools.bench import competitor_counts as counts, competitor_resources

    if not sys.platform.startswith('linux'):
        return {'unavailable': 'peak RSS requires Linux wait4'}
    samples = {arm: [] for arm in ARMS}
    faults = {key: {arm: [] for arm in ARMS} for key in KV_FAULTS}
    orders = list(programs.round_orders(ARMS, 3, f'{programs.SEED}/kv/{case.name}/rss'))
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        (root / 'input').write_bytes(case.data)
        for order in orders:
            for arm in order:
                program = programs.artifact(dirs[arm], 'unified-release')
                results, reason = counts.collect(counts.resource_sample, program, case, root, 1, 120)
                if reason:
                    return {'unavailable': f'{arm} — {reason}'}
                samples[arm].append(results[0]['peak_rss_kib'])
                for key in KV_FAULTS:
                    faults[key][arm].append(results[0][key])
    return {'method': competitor_resources.METHOD, 'orders': orders, 'samples_kib': samples, **faults}


def kv_io_pair(dirs, case):
    """Trace only after the native samples, against the same validated input."""
    from tools.bench import competitor_counts as counts

    pair = {}
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        (root / 'input').write_bytes(case.data)
        for arm in ARMS:
            program = programs.artifact(dirs[arm], 'unified-release')
            results, reason = counts.collect(counts.kv_calls, program, case, root, 1, 60)
            pair[arm] = {'unavailable': reason} if reason else results[0]
    return pair


def revision(tree):
    return subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=tree, text=True).strip()


def cpu_model():
    try:
        lines = subprocess.check_output(['lscpu'], text=True, env={**os.environ, 'LC_ALL': 'C'}, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return next((line.partition(':')[2].strip() for line in lines.splitlines()
                 if line.strip().startswith('Model name:')), None)


def run(base, scope, output):
    output.mkdir(parents=True, exist_ok=True)
    selected = engines(scope)
    names = set()
    for keys in selected.values():
        if 'unified-release' in keys or 'clang-wasm' in keys:
            names.add('clang')
        if 'clang-wasm' in keys:
            names.add('wasm-ld')
        if set(keys).intersection(programs.WASM):
            names.add('node')
    if any('unified-release' in selected.get(name, ()) for name in NATIVE_REFERENCES):
        names.add('objdump')
    tools = {name: shutil.which(name) for name in sorted(names)}
    if not all(tools.values()):
        raise RuntimeError(f'missing tool in {tools}')
    report = {'schema': 'crank.optimization-trials.v1', 'scope': scope, 'base_sha': revision(base),
              'host': programs.system_info({**tools, 'zig': None}), 'complete': False, 'workloads': {}}
    host = report['host']
    host['architecture'] = platform.machine()
    # Linux arm64 may expose only the architecture in /proc/cpuinfo.
    if not host.get('cpu') or host['cpu'] == host['architecture']:
        host['cpu'] = cpu_model() or host.get('cpu')
    trees = {'base': base, 'candidate': programs.ROOT}
    try:
        with tempfile.TemporaryDirectory() as work:
            for name, keys in selected.items():
                dirs = {arm: Path(work) / arm / name for arm in ARMS}
                cases = trial_cases(name)
                focused = []
                for case in focused_cases(name):
                    if case.name in cases:
                        raise ValueError(f'{name}/{case.name}: duplicate paired input')
                    focused.append(case.name)
                    cases[case.name] = replace(case, stderr=case.stderr or b'')
                record = {'inputs': {key: case.metadata() for key, case in cases.items()}, 'engines': {}}
                report['workloads'][name] = record
                for engine in keys:
                    print(f'{name} / {engine}', flush=True)
                    builds = {arm: build(trees[arm], dirs[arm], name, engine) for arm in ARMS}
                    save_scan_modules(name, engine, dirs, output)
                    if engine == 'unified-release' and name in NATIVE_REFERENCES:
                        reference = Path(work) / 'reference' / name
                        record['reference'] = native_reference(name, reference, output / name / 'c', cases, tools)
                        for arm, directory in dirs.items():
                            save_native_evidence(directory, engine, output / name / arm, tools)
                    compact = {}
                    if name == 'kv' and engine == 'unified-release':
                        compact = {case.name: case for case in compact_cases()}
                        record['inputs'].update({key: case.metadata() for key, case in compact.items()})
                    result = trial(name, engine, cases | compact, dirs, tools, [*focused, *compact])
                    record['engines'][engine] = {'builds': builds, **result}
                    if name == 'word-count' and engine == 'direct-wasm':
                        record['lt_one'] = word_fold_trial(Path(work), output, dirs['candidate'],
                                                           builds['candidate'], cases, tools, focused)
                    if compact:
                        record['medium_io_calls'] = kv_io_pair(dirs, cases['medium'])
                        record['compact_io_calls'] = {key: kv_io_pair(dirs, case) for key, case in compact.items()}
                if name == 'kv' and 'unified-release' in keys:
                    rss = record['peak_rss'] = {size: kv_peak_rss(dirs, cases[size]) for size in programs.SIZES}
                    for case in kv_window_cases():
                        record['inputs'][case.name] = {**case.metadata(), 'store_bytes': len(case.files[0][1])}
                        rss[case.name] = kv_peak_rss(dirs, case)
                    retained, slid = (rss[key] for key in KV_WINDOW_CASES)
                    if 'samples_kib' in retained and 'samples_kib' in slid:
                        record['window_peak_delta_kib'] = {
                            arm: statistics.median(retained['samples_kib'][arm]) - statistics.median(slid['samples_kib'][arm])
                            for arm in ARMS}
                if name in CROSS_HOST and all(engine in keys for engine in programs.WASM):
                    record['candidate_engine_pair'] = candidate_engine_pair(name, dirs['candidate'], cases['large'], tools)
        report['complete'] = True
    finally:
        programs.write_json(output / 'paired.json', report)
        (output / 'summary.md').write_text(summary(report), encoding='utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base', required=True, type=Path)
    parser.add_argument('--print-scope', action='store_true', help='select affected cells from the Git diff')
    parser.add_argument('--scope', choices=SCOPES, default='all')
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
