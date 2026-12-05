"""Owner-run, paired compile_path experiment; never runs generated programs.

Only compile_path is timed. Lowering, exact IR equality, hashes and reporting are
outside that interval. Both modes use the same source, process and interpreter.
"""
import argparse
from contextlib import ExitStack
import copy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import random
import statistics
import subprocess
import sys
import time
from unittest.mock import patch

ROOT = Path('/home/cristianvn/Work/Dev/Repos/cnwebify/language-prototype')
sys.path.insert(0, str(ROOT))
from frontend import Node, Token
from ir import lower
from modules import compile_path

INPUTS = ('examples/config-arena-report.uni', 'examples/owning-key-policies.uni')
MODES = ('current-hooks', 'standard-deepcopy')


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def git(*args):
    return subprocess.check_output(['git', '-C', str(ROOT), *args]).decode()


def source_state():
    paths = git('ls-files', '--cached', '--others', '--exclude-standard', '-z').split('\0')
    return {'commit': git('rev-parse', 'HEAD').strip(), 'status': git('status', '--porcelain'),
            'sources': {p: sha(ROOT / p) for p in sorted(set(paths)) if p and (ROOT / p).is_file()}}


def hooks(mode):
    context = ExitStack()
    if mode == 'standard-deepcopy':
        context.enter_context(patch.object(Node, '__deepcopy__', None))
        context.enter_context(patch.object(Token, '__deepcopy__', None))
    return context


def compile_and_check(source, mode, reference=None, timed=False):
    with hooks(mode):
        if timed:
            start = time.perf_counter_ns()
        _, checker, diagnostics, _ = compile_path(ROOT / source)
        if timed:
            elapsed_ms = (time.perf_counter_ns() - start) / 1e6
        else:
            elapsed_ms = None
        if diagnostics:
            raise AssertionError([d.message for d in diagnostics])
        # Lower under the same copy mode, but never include lowering in the
        # compile_path sample. Compare full structured dumps, not only digests.
        dump = lower(checker).dump()
    if reference is not None and dump != reference:
        raise AssertionError('Lowered IR differs: ' + source + ' / ' + mode)
    return elapsed_ms, dump


def stats(values):
    return {'median': statistics.median(values), 'min': min(values), 'max': max(values)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--rounds', type=int, default=7)
    parser.add_argument('--seed', type=int, default=815293)
    parser.add_argument('--allow-dirty', action='store_true', help='record a deliberate dirty snapshot')
    args = parser.parse_args()
    if args.rounds < 3:
        parser.error('at least three paired rounds required')
    before = source_state()
    if before['status'] and not args.allow_dirty:
        parser.error('clean committed snapshot required unless --allow-dirty is explicit')
    if Node.__dict__.get('__deepcopy__') is None or Token.__dict__.get('__deepcopy__') is None:
        parser.error('current Node and Token copy hooks are required')
    if sys.platform.startswith('linux'):
        tracer = next(line.split(':', 1)[1].strip() for line in Path('/proc/self/status').read_text().splitlines() if line.startswith('TracerPid:'))
        if tracer != '0':
            parser.error('run outside tracing')
    dest = args.output_dir.resolve()
    dest.mkdir(parents=True, exist_ok=False)
    started = datetime.now(timezone.utc).isoformat()
    python_binary = Path(sys.executable).resolve()
    runtime = {'executable': str(python_binary), 'binary_sha256': sha(python_binary),
               'version': sys.version, 'platform': platform.platform(), 'machine': platform.machine(),
               'stdlib_copy': {'path': copy.__file__, 'sha256': sha(copy.__file__)}}
    report = {'format': 'unified.ast-copy-pairs.v1', 'started_utc': started,
              'source_state': before, 'harness_sha256': sha(__file__), 'python': runtime,
              'seed': args.seed, 'rounds': args.rounds, 'inputs': list(INPUTS),
              'modes': list(MODES), 'samples': [], 'reference_ir': {},
              'scope': 'compile_path only; lower and full IR equality outside timers; same process; unmanaged caches',
              'warmups': 'one untimed compile_path+lower per input and mode',
              'load_start': os.getloadavg() if hasattr(os, 'getloadavg') else None}
    references = {}
    for index, source in enumerate(INPUTS):
        _, reference = compile_and_check(source, 'standard-deepcopy')
        compile_and_check(source, 'current-hooks', reference)
        references[source] = reference
        path = dest / ('reference-' + str(index) + '.ir.json')
        path.write_text(json.dumps(reference, sort_keys=True, indent=2) + '\n')
        report['reference_ir'][source] = {'file': path.name, 'sha256': sha(path)}
    rng = random.Random(args.seed)
    for round_id in range(args.rounds):
        inputs = list(INPUTS)
        rng.shuffle(inputs)
        for source in inputs:
            modes = list(MODES)
            rng.shuffle(modes)
            for mode in modes:
                elapsed, _ = compile_and_check(source, mode, references[source], timed=True)
                report['samples'].append({'round': round_id, 'input': source, 'mode': mode,
                                          'compile_path_ms': elapsed, 'exact_ir_match': True})
    report['summaries'] = {}
    for source in INPUTS:
        rows = [row for row in report['samples'] if row['input'] == source]
        indexed = {(row['round'], row['mode']): row['compile_path_ms'] for row in rows}
        standard = [indexed[i, 'standard-deepcopy'] for i in range(args.rounds)]
        current = [indexed[i, 'current-hooks'] for i in range(args.rounds)]
        delta = [a-b for a,b in zip(current,standard)]
        reduction = [100*(1-a/b) for a,b in zip(current,standard)] if all(standard) else None
        report['summaries'][source] = {'standard_deepcopy_ms': stats(standard),
             'current_hooks_ms': stats(current), 'paired_current_minus_standard_ms': stats(delta),
             'paired_reduction_percent': stats(reduction) if reduction is not None else None,
             'paired_reduction_samples_percent': reduction}
    if sha(__file__) != report['harness_sha256']:
        raise AssertionError('Experiment harness changed')
    if source_state() != before or sha(python_binary) != runtime['binary_sha256'] or sha(copy.__file__) != runtime['stdlib_copy']['sha256']:
        raise AssertionError('Source, Python or copy implementation changed')
    for record in report['reference_ir'].values():
        if sha(dest / record['file']) != record['sha256']:
            raise AssertionError('Reference IR changed')
    report['post_hashes_verified'] = True
    report['load_end'] = os.getloadavg() if hasattr(os, 'getloadavg') else None
    report['finished_utc'] = datetime.now(timezone.utc).isoformat()
    (dest / 'raw.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps(report['summaries'], indent=2))


if __name__ == '__main__':
    main()
