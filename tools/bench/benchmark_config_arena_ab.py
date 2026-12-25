"""Paired config-arena index A/B: no-clock oracle preflight, then interleaved timings.

Two source trees (baseline and candidate, each a git ref or a directory) are
snapshotted under --output-dir and built with their own compiler. One command:

    python3 tools/bench/benchmark_config_arena_ab.py run --baseline origin/dev \\
        --candidate HEAD --output-dir OUT [--samples 5]

1. verifies native and Direct Wasm output for every oracle case without clocks,
   with three checked warmups for fourth-call Direct Wasm runs;
2. records clock-free structural counts on the large input in each tree's
   interpreter (index growths, key hashes, UTF-8 validations, key copies);
3. times native process and Direct Wasm first/fourth guest calls, alternating
   baseline and candidate inside every cell (ABBA across rounds);
4. records Linux wait4 peak RSS for both trees and backends, untimed;
5. records V8 --trace-wasm-inlining decision counts for Direct Wasm, untimed.

`verify` runs steps 1-2 only; `counts SOURCE...` prints step 2 for any trees.
"""
import argparse
from datetime import datetime, timezone
import base64
import json
import os
from pathlib import Path
import platform
import random
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.bench import benchmark_config_arena as arena
from tools.bench import benchmark_optimizations as control
from crank_lang.tooling.benchmark_rss import METHOD as RSS_METHOD, run_with_peak_rss
from tools.bench import config_arena_counters as counters
from tools.bench.tree_layout import in_tree

ROOT = Path(__file__).resolve().parents[2]
FORMAT = 'unified.config-arena-ab.v1'
VARIANTS = ('baseline', 'candidate')
BACKENDS = {'native': ('process',), 'direct-wasm': ('first', 'fourth')}
WARMUPS = {'process': 0, 'first': 0, 'fourth': 3}
# Same workload program and host adapters, so only the library under test differs.
SHARED = ('examples/config-arena-report.crk', 'tools/bench/benchmark_programs_wasm.mjs', 'runtime/js/wasm-runtime.mjs',
          'benchmarks/config-arena/verify_wasm.mjs')
INLINING = {'decided_to_inline': 'decided to inline!',
            'not_enough_budget': 'not enough inlining budget',
            'not_called_often_enough': 'not called often enough',
            'considered_calls': 'considering call',
            'direct_call_inlined': 'inlining direct call'}
GUEST_RECORD = re.compile(r'\{"status":.*?"guest_ms":[-+0-9.eE]+\}')


def write(path, value):
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + '\n')


def run(args, *, data=None, cwd=None, check=True, timeout=600):
    result = subprocess.run(args, input=data, cwd=cwd, capture_output=True, timeout=timeout)
    if check and result.returncode:
        raise RuntimeError(f'{args}: exit {result.returncode}: {result.stderr.decode(errors="replace")}')
    return result


def _work_tree_root(path):
    found = run(['git', '-C', str(path), 'rev-parse', '--show-toplevel'], check=False)
    return found.returncode == 0 and Path(found.stdout.decode().strip()).resolve() == path.resolve()


def snapshot(spec, target):
    """Copy a committed ref (git archive) or a directory's tracked and untracked files."""
    target.mkdir(parents=True)
    path = Path(spec)
    if path.is_dir() and not _work_tree_root(path):
        # An exported tree (git archive) has no repository of its own; inside an
        # ignored directory git would list nothing and report the outer HEAD.
        for source in sorted(path.rglob('*')):
            if source.is_file() and '__pycache__' not in source.parts:
                (target / source.relative_to(path)).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target / source.relative_to(path))
        return {'spec': spec, 'kind': 'export', 'head': None, 'dirty': '', 'sources': control.pins(target)}
    if path.is_dir():
        listed = run(['git', '-C', str(path), 'ls-files', '--cached', '--others',
                      '--exclude-standard', '-z']).stdout.decode().split('\0')
        for name in filter(None, listed):
            source = path / name
            if source.is_file():
                (target / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target / name)
        state = run(['git', '-C', str(path), 'rev-parse', 'HEAD']).stdout.decode().strip()
        dirty = run(['git', '-C', str(path), 'status', '--porcelain']).stdout.decode()
        return {'spec': spec, 'kind': 'directory', 'head': state, 'dirty': dirty,
                'sources': control.pins(target)}
    commit = control.git('rev-parse', '--verify', spec + '^{commit}').strip()
    archive = target.parent / 'source.tar'
    run(['git', '-C', str(ROOT), 'archive', '--format=tar', '--output', str(archive), commit])
    with tarfile.open(archive) as stream:
        stream.extractall(target, filter='data')
    return {'spec': spec, 'kind': 'ref', 'head': commit, 'dirty': '',
            'archive_sha256': arena.sha(archive.read_bytes()), 'sources': control.pins(target)}


def source(dest, variant):
    return dest / variant / 'source'


def artifact(dest, variant, backend):
    return dest / variant / backend / ('module.wasm' if backend == 'direct-wasm' else 'program')


def build_commands(dest, variant):
    tree = source(dest, variant)
    uni = [sys.executable, str(tree / 'crank'), 'build', str(tree / 'examples/config-arena-report.crk')]
    return {'native': [*uni, '--target', 'native', '--release', '--native-artifact', 'exe',
                       '-o', str(dest / variant / 'native')],
            'direct-wasm': [*uni, '--target', 'wasm', '--wasm-backend', 'direct',
                            '-o', str(dest / variant / 'direct-wasm')]}


# The host adapter may differ only inside the env import object, whose entries the
# workload binds by name; any other difference stops the run.
IMPORTS_ONLY = 'runtime/js/wasm-runtime.mjs'
IMPORTS_OPEN, IMPORTS_CLOSE = '  const imports = {env: {', '  }};'


def imports_only_changed(base_text, candidate_text):
    """True when candidate_text differs from base_text only inside the env import object."""
    import difflib
    base, candidate = base_text.splitlines(), candidate_text.splitlines()
    if base.count(IMPORTS_OPEN) != 1:
        return False
    start = base.index(IMPORTS_OPEN)
    end = base.index(IMPORTS_CLOSE, start) if IMPORTS_CLOSE in base[start:] else -1
    opcodes = difflib.SequenceMatcher(None, base, candidate, autojunk=False).get_opcodes()
    return end > start and all(tag == 'equal' or start < i1 <= i2 <= end
                               for tag, i1, i2, _, _ in opcodes)


# The workload may differ only in how its entry point binds IO: imports, the main
# signature and the `with IO = ...` binding. Every other line (all the work it
# measures) must match, and prepare() then requires the workload's own calls in
# the counted interpreter run to match too.
WORKLOAD = 'examples/config-arena-report.crk'
WORKLOAD_MODULE = 'examples.config-arena-report.'
ENTRY_LINE = re.compile(r'(?:'
                        r'import [\w.]+(?:\.\{[\w, ]*\})?'
                        r'|import "[^"]*"(?: as \w+)?'  # the parser was core:config_arena before it was core:config
                        r'|fn main\((?:\w+: Host)?\) -> (?:\w+!)?\w+ \{'
                        r'|with IO = (?:IO \{\}|(?:[\w.]+\.)?stdio\(\w+\)) \{'
                        r')?')


NAMESPACE_IMPORT = re.compile(r'^\s*import "[^"]*?(\w+)"', re.MULTILINE)
SELECTIVE_IMPORT = re.compile(r'^\s*import [\w.]*?(\w+)\.\{([\w, ]*)\}', re.MULTILINE)


def unqualified(text, selective):
    """text without the `namespace.` qualifier of every name that `selective` imports from that namespace."""
    for namespace in NAMESPACE_IMPORT.findall(text):
        names = selective.get(namespace, ())
        if names:
            text = re.sub(rf'(?<![\w.]){re.escape(namespace)}\.({"|".join(map(re.escape, names))})\b', r'\1', text)
    return text


def normalised(base_text, candidate_text):
    """Both workloads with module qualifiers removed from names the other copy imports selectively."""
    selective = {}
    for text in (base_text, candidate_text):
        for module, names in SELECTIVE_IMPORT.findall(text):
            selective.setdefault(module, set()).update(name for name in re.split(r'[, ]+', names) if name)
    return unqualified(base_text, selective), unqualified(candidate_text, selective)


def entry_only_changed(base_text, candidate_text):
    """True when the two workloads differ only in import, main signature or IO binding lines.

    A `namespace.name` qualifier is dropped first when the namespace is imported by qualified
    path and `name` is selectively imported from it by either copy, so a rewrite from
    selective to qualified imports compares equal while any other edit still differs."""
    import difflib
    base, candidate = (text.splitlines() for text in normalised(base_text, candidate_text))
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, base, candidate, autojunk=False).get_opcodes():
        if tag != 'equal' and not all(ENTRY_LINE.fullmatch(line.strip())
                                      for line in base[i1:i2] + candidate[j1:j2]):
            return False
    return True


def workload_calls(counts):
    """Calls into the workload's own functions in one counted interpreter run."""
    return {name: calls for name, calls in counts['raw']['calls'].items() if name.startswith(WORKLOAD_MODULE)}


# A top-level helper of the host adapter (a float formatter, say) may also change
# when only env entries the workload never imports can reach it. changed_sources()
# names those entries; prepare() then refuses the run if either built module
# imports one. Changed constants must be cheap to evaluate at module load.
TOP_DECLARATION = re.compile(r'(?:export )?(?:async )?(?:function\*? |const |let )(\w+)')
ENV_ENTRY = re.compile(r'    (?:async )?(\w+)\s*(?:[(:]|,?$)')
ARROW = re.compile(r'(?:\w+|\([\w, ]*\)) =>')
LOAD_CALL = re.compile(r'[\w$)\]]\s*\(|\bnew\b|\bawait\b|`')


def top_blocks(lines):
    """Top-level declarations: name -> (first, last) line index; None on a duplicate or unclosed one."""
    blocks, index = {}, 0
    while index < len(lines):
        match = TOP_DECLARATION.match(lines[index])
        first = index
        index += 1
        if not match:
            continue
        if lines[first].rstrip().endswith('{'):
            while index < len(lines) and not lines[index].startswith('}'):
                index += 1
            if index == len(lines):
                return None
            index += 1
        if match.group(1) in blocks:
            return None
        blocks[match.group(1)] = (first, index - 1)
    return blocks


def load_safe(block):
    """A function, or a constant whose initializer calls nothing at module load."""
    match = TOP_DECLARATION.match(block[0])
    if 'function' in block[0][:match.end()]:
        return True
    initializer = block[0][match.end():]
    if not initializer.startswith(' = '):
        return False
    initializer = initializer[3:]
    if ARROW.match(initializer):
        return True
    return len(block) == 1 and initializer.endswith(';') and not LOAD_CALL.search(initializer)


def uses(line, names):
    return any(re.search(r'(?<![\w$.])' + re.escape(name) + r'(?![\w$])', line) for name in names)


def helper_reach(base_text, candidate_text, others=()):
    """Env entries that reach a changed top-level helper, or None when the change is not of that kind.

    Outside the changed helpers and full-line comments the adapters must differ
    only inside the env import object; a changed helper may be used only by env
    entries and other changed or reaching helpers, never by any other line or
    by the other shared host files (others).
    """
    texts = [base_text.splitlines(), candidate_text.splitlines()]
    blocks = [top_blocks(lines) for lines in texts]
    if None in blocks:
        return None
    body = [{name: lines[a:b + 1] for name, (a, b) in found.items()} for lines, found in zip(texts, blocks)]
    holder = [next((name for name, block in found.items() if IMPORTS_OPEN in block), None) for found in body]
    if None in holder or holder[0] != holder[1]:
        return None
    changed = {name for name in body[0].keys() | body[1].keys()
               if name != holder[0] and body[0].get(name) != body[1].get(name)}
    if not changed:
        return None
    if not all(load_safe(found[name]) for found in body for name in changed & found.keys()):
        return None
    reaching = set(changed)
    while True:
        grown = {name for found in body for name, block in found.items()
                 if name != holder[0] and name not in reaching and uses('\n'.join(block), reaching)}
        if not grown:
            break
        reaching |= grown
    entries, skeletons = set(), []
    for lines, found in zip(texts, blocks):
        hidden = {index for name in reaching & found.keys() for index in range(found[name][0], found[name][1] + 1)}
        skeleton, env, entry = [], False, None
        for index, line in enumerate(lines):
            if index in hidden or (not line.strip()) or line.startswith('//'):
                continue
            skeleton.append(line)
            if line == IMPORTS_OPEN:
                env = True
                continue
            if env and line == IMPORTS_CLOSE:
                env, entry = False, None
                continue
            if env:
                match = ENV_ENTRY.match(line)
                entry = match.group(1) if match else entry
            if uses(line, reaching):
                if not env or entry is None:
                    return None
                entries.add('env.' + entry)
        skeletons.append('\n'.join(skeleton) + '\n')
    if any(uses(text, reaching) for text in others) or not imports_only_changed(*skeletons):
        return None
    return entries


def present_names(sources):
    """sources with a shared file of an old tree under its present path."""
    if any(name.startswith('crank_lang/') for name in sources):
        return sources
    moved = {Path(name).name: name for name in SHARED if name.startswith(('runtime/', 'tools/'))}
    return {moved.get(name, name): digest for name, digest in sources.items()}


def shared_text(tree, name):
    """A shared file with its imports spelled by file name, so that moving a file changes nothing."""
    return re.sub(r"""(['"])\.\.?/[^'"]*?([\w-]+\.mjs)\1""", r'\1./\2\1', in_tree(tree, name).read_text())


def changed_sources(snapshots, trees=None, unreached=None):
    """Changed source names; unreached collects env imports the built workload must not import."""
    base, candidate = (present_names(snapshots[v]['sources']) for v in VARIANTS)
    for name in SHARED:
        if name in base and base[name] == candidate.get(name):
            continue
        texts = (tuple(shared_text(trees[v], name) for v in VARIANTS)
                 if name in base and name in candidate and trees is not None else None)
        if texts and texts[0] == texts[1]:
            continue
        if texts and name == IMPORTS_ONLY and imports_only_changed(*texts):
            continue
        if texts and name == IMPORTS_ONLY and unreached is not None:
            others = [shared_text(trees[v], other) for v in VARIANTS for other in SHARED
                      if other not in (IMPORTS_ONLY, WORKLOAD) and in_tree(trees[v], other).exists()]
            entries = helper_reach(*texts, others)
            if entries is not None:
                unreached.update(entries)
                continue
        if texts and name == WORKLOAD and entry_only_changed(*texts):
            continue
        raise AssertionError('Workload or host adapter differs between trees: ' + name)
    return sorted(name for name in base.keys() | candidate.keys() if base.get(name) != candidate.get(name))


def wasm_imports(tools, module):
    """module.name of every import the built module declares."""
    script = ("const fs = require('fs'); console.log(JSON.stringify(WebAssembly.Module.imports("
              "new WebAssembly.Module(fs.readFileSync(process.argv[1]))).map(i => i.module + '.' + i.name)))")
    return set(json.loads(run([tools['node'], '-e', script, str(module)]).stdout))


def guest_args(tools, tree, module, expected, warmups, extra=()):
    return [tools['node'], *arena.NODE_FLAGS, *extra, str(in_tree(tree, 'tools/bench/benchmark_programs_wasm.mjs')),
            str(module), str(warmups), str(expected[0]), base64.b64encode(expected[1]).decode()]


def check_guest(text, wire, expected, label):
    found = GUEST_RECORD.findall(text)
    if len(found) != 1:
        raise AssertionError(f'{label}: expected one guest record, found {len(found)}')
    record = json.loads(found[0])
    actual = (record.pop('status'), base64.b64decode(record.pop('stdout_base64'), validate=True))
    if actual != expected or record.pop('consumed_bytes') != len(wire):
        raise AssertionError(f'{label}: guest output differs from the oracle')
    return record


def verify_variant(dest, variant, tools):
    """Every oracle case on both backends; no clocks are read."""
    tree = source(dest, variant)
    native, module = artifact(dest, variant, 'native'), artifact(dest, variant, 'direct-wasm')
    checked = 0
    workloads = {wire for wire, _ in arena.workloads().values()}
    for wire, expected in arena.verification_cases().items():
        result = run([str(native)], data=wire, check=False)
        if (result.returncode, result.stdout) != expected:
            raise AssertionError(f'{variant} native: expected {expected!r}, got {(result.returncode, result.stdout)!r}')
        checked += 1
        repeats = 4 if wire in workloads else 1
        output = run([tools['node'], str(tree / 'benchmarks/config-arena/verify_wasm.mjs'),
                      str(module), str(repeats)], data=wire)
        records = json.loads(output.stdout)
        if len(records) != repeats:
            raise AssertionError('Incorrect checked call count')
        for record in records:
            actual = (record['status'], base64.b64decode(record['stdout_base64'], validate=True))
            if actual != expected or record['consumed_bytes'] != len(wire):
                raise AssertionError(f'{variant} direct-wasm: incorrect checked guest call')
        checked += repeats
    return checked


def structural_counts(tree, input_name='large'):
    """Clock-free work counts from tree's own interpreter, checked against the oracle."""
    wire, expected = arena.workloads()[input_name]
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / 'input.cfg'
        path.write_bytes(wire)
        output = run([sys.executable, '-I', str(ROOT / 'tools/bench/config_arena_counters.py'),
                      '--root', str(tree), '--input', str(path)], timeout=3600)
    raw = json.loads(output.stdout)
    return {'input': input_name, 'raw': raw, 'summary': counters.summarize(raw, expected)}


def artifact_pins(dest):
    return {variant: {backend: {'sha256': arena.sha(artifact(dest, variant, backend).read_bytes()),
                                'bytes': artifact(dest, variant, backend).stat().st_size}
                      for backend in BACKENDS} for variant in VARIANTS}


def assert_unchanged(dest, record):
    for variant in VARIANTS:
        if control.pins(source(dest, variant)) != record['snapshots'][variant]['sources']:
            raise AssertionError('Snapshot drift: ' + variant)
    if artifact_pins(dest) != record['artifacts']:
        raise AssertionError('Artifact drift')


def prepare(dest, specs, tools, *, counts=True, input_name='large'):
    record = {'format': FORMAT, 'specs': specs, 'harness': {'head': control.git('rev-parse', 'HEAD').strip(),
              'dirty': control.git('status', '--porcelain')},
              'tools': control.tool_pins({'node': tools['node']}), 'python': sys.version,
              'node_flags': arena.NODE_FLAGS, 'verification_fingerprint': arena.verification_fingerprint(),
              'snapshots': {}, 'commands': {}, 'verified_calls': {}, 'structural_counts': {}}
    for variant in VARIANTS:
        record['snapshots'][variant] = snapshot(specs[variant], source(dest, variant))
    unreached = set()
    record['changed_sources'] = changed_sources(record['snapshots'], {v: source(dest, v) for v in VARIANTS},
                                                unreached)
    for variant in VARIANTS:
        record['commands'][variant] = build_commands(dest, variant)
        for backend, command in record['commands'][variant].items():
            (dest / variant / backend).mkdir(parents=True, exist_ok=True)
            run(command, cwd=source(dest, variant))
    record['artifacts'] = artifact_pins(dest)
    if unreached:
        for variant in VARIANTS:
            imported = wasm_imports(tools, artifact(dest, variant, 'direct-wasm')) & unreached
            if imported:
                raise AssertionError(f'{variant} workload imports a changed host helper: {sorted(imported)}')
        record['unreached_host_imports'] = sorted(unreached)
    for variant in VARIANTS:
        record['verified_calls'][variant] = verify_variant(dest, variant, tools)
        if counts:
            record['structural_counts'][variant] = structural_counts(source(dest, variant), input_name)
    if WORKLOAD in record['changed_sources']:
        if not counts:
            raise AssertionError('Workload entry differs between trees; its call trace needs the counts run')
        traces = [workload_calls(record['structural_counts'][v]) for v in VARIANTS]
        if not traces[0] or traces[0] != traces[1]:
            raise AssertionError(f'Workload call trace differs between trees: {traces[0]} != {traces[1]}')
        record['workload_calls'] = traces[0]
    assert_unchanged(dest, record)
    write(dest / 'verification.json', record)
    return record


def cells(inputs):
    return [(backend, mode, name) for name in inputs for backend, modes in BACKENDS.items() for mode in modes]


def jobs(rounds, inputs, seed=arena.SEED):
    """Shuffled cells per round; inside a cell both variants run back to back, ABBA by round."""
    rng = random.Random(seed)
    all_cells = cells(inputs)
    starters = {cell: rng.choice(VARIANTS) for cell in all_cells}
    for round_id in range(rounds):
        order = all_cells.copy()
        rng.shuffle(order)
        for cell in order:
            variants = sorted(VARIANTS, key=lambda v: v != starters[cell])
            if round_id % 2:
                variants.reverse()
            for variant in variants:
                yield round_id, *cell, variant


def timed(dest, variant, backend, mode, wire, expected, tools):
    if backend == 'native':
        start = time.perf_counter_ns()
        result = run([str(artifact(dest, variant, backend))], data=wire, check=False)
        elapsed = (time.perf_counter_ns() - start) / 1e6
        if (result.returncode, result.stdout) != expected:
            raise AssertionError(f'{variant} native output differs from the oracle')
        return {'process_ms': elapsed}
    args = guest_args(tools, source(dest, variant), artifact(dest, variant, backend), expected, WARMUPS[mode])
    start = time.perf_counter_ns()
    result = run(args, data=wire)
    elapsed = (time.perf_counter_ns() - start) / 1e6
    metrics = check_guest(result.stdout.decode(), wire, expected, f'{variant} {mode}')
    return {'process_ms': elapsed, **{k: metrics[k] for k in ('guest_ms', 'compile_ms', 'instantiate_ms')}}


def rss(dest, variant, backend, wire, expected, tools):
    if backend == 'native':
        args = [str(artifact(dest, variant, backend))]
    else:
        args = guest_args(tools, source(dest, variant), artifact(dest, variant, backend), expected, 0)
    result = run_with_peak_rss(args, input=wire, cwd=ROOT, timeout=300)
    if backend == 'native':
        if (result.returncode, result.stdout) != expected:
            raise AssertionError(f'{variant} native RSS run differs from the oracle')
    else:
        if result.returncode:
            raise RuntimeError(f'{variant} RSS guest failed: ' + result.stderr.decode(errors='replace'))
        check_guest(result.stdout.decode(), wire, expected, f'{variant} RSS')
    if type(result.peak_rss_kib) is not int or result.peak_rss_kib < 0:
        raise RuntimeError('missing or invalid Linux child peak RSS')
    return result.peak_rss_kib


def inlining(dest, variant, mode, wire, expected, tools):
    """Untimed V8 trace; decisions depend on tier-up feedback, so repeat and keep every run."""
    args = guest_args(tools, source(dest, variant), artifact(dest, variant, 'direct-wasm'), expected,
                      WARMUPS[mode], ('--trace-wasm-inlining',))
    result = run(args, data=wire)
    text = result.stdout.decode(errors='replace') + result.stderr.decode(errors='replace')
    check_guest(text, wire, expected, f'{variant} trace')
    return {key: text.count(needle) for key, needle in INLINING.items()}


def summaries(samples, inputs):
    result = []
    for backend, mode, name in cells(inputs):
        selected = [s for s in samples if (s['backend'], s['mode'], s['input']) == (backend, mode, name)]
        for metric in (('process_ms',) if backend == 'native' else ('guest_ms', 'compile_ms', 'process_ms')):
            per = {v: arena.stats([s['metrics'][metric] for s in selected if s['variant'] == v]) for v in VARIANTS}
            result.append({'backend': backend, 'mode': mode, 'input': name, 'metric': metric, **per,
                           **control.paired_summary(selected, 'baseline', 'candidate', metric)})
    return result


def counts_table(record):
    keys = ('entries', 'index_initial_buckets', 'index_growths', 'key_hashes', 'key_hashes_in_growth',
            'key_hashes_outside_growth_per_entry', 'utf8_validations_per_insert',
            'utf8_validated_bytes_other', 'key_bytes_copied', 'key_bytes_copied_per_entry',
            'key_copies_per_composite_byte', 'value_bytes_copied')
    name = next(iter(record.values()))['input']
    lines = [f'| Structural count ({name} input) | ' + ' | '.join(record) + ' |',
             '| --- |' + ' ---: |' * len(record)]
    for key in keys:
        cells_ = []
        for variant in record:
            value = record[variant]['summary'][key]
            cells_.append(f'{value:.3f}' if isinstance(value, float) else str(value))
        lines.append(f'| {key} | ' + ' | '.join(cells_) + ' |')
    return lines


def render(record):
    interval = control.interval
    lines = ['# Config-arena index A/B', '',
             f"Baseline `{record['snapshots']['baseline']['head']}` ({record['specs']['baseline']}); "
             f"candidate `{record['snapshots']['candidate']['head']}` ({record['specs']['candidate']}).", '',
             'Changed sources: ' + (', '.join(f'`{n}`' for n in record['changed_sources']) or 'none'), '']
    if record['structural_counts']:
        lines += counts_table(record['structural_counts']) + ['']
    lines += [f"{record['rounds']} rounds; each cell runs baseline and candidate back to back, order reversed on odd rounds.",
              'Native: whole-process wall time. Direct Wasm: guest call time (first, or fourth after three checked warmups), '
              'compile time and whole Node process time are separate metrics.', '',
              '| Input | Backend | Call | Metric | Baseline ms | Candidate ms | Paired Δ ms | Paired ratio |',
              '| --- | --- | --- | --- | ---: | ---: | ---: | ---: |']
    for row in record['summaries']:
        ratio = interval(row['ratio']) if row['ratio'] is not None else 'undefined'
        lines.append(f"| {row['input']} | {row['backend']} | {row['mode']} | {row['metric']} | "
                     f"{interval(row['baseline'])} | {interval(row['candidate'])} | {interval(row['delta_ms'])} | {ratio} |")
    lines += ['', '| Backend | Variant | Peak RSS KiB (large, first call), observations |', '| --- | --- | --- |']
    for backend in BACKENDS:
        for variant in VARIANTS:
            values = [o['kib'] for o in record['rss'] if (o['backend'], o['variant']) == (backend, variant)]
            lines.append(f"| {backend} | {variant} | {', '.join(map(str, values))} |")
    lines += ['', '| Variant | Call | ' + ' | '.join(INLINING) + ' |', '| --- | --- |' + ' ---: |' * len(INLINING)]
    for variant in VARIANTS:
        for mode in BACKENDS['direct-wasm']:
            runs = [o['counts'] for o in record['inlining'] if (o['variant'], o['mode']) == (variant, mode)]
            lines.append(f'| {variant} | {mode} | ' + ' | '.join(
                '/'.join(str(r[key]) for r in runs) for key in INLINING) + ' |')
    lines += ['', 'Values are median [observed min–max], not confidence intervals; Δ is candidate minus baseline, '
              'ratio is candidate / baseline. RSS and V8 inlining traces are separate untimed runs on the large '
              'input; inlining counts are per run (slash-separated) and depend on tier-up feedback. No machine-wide '
              'isolation; inspect raw.json for pins and every sample.', '']
    return '\n'.join(lines)


def measure(dest, record, tools, rounds, inputs, rss_rounds, trace_rounds):
    assert_unchanged(dest, record)
    data = arena.workloads()
    record.update(rounds=rounds, inputs=list(inputs), seed=arena.SEED, samples=[], rss=[], inlining=[],
                  started_utc=datetime.now(timezone.utc).isoformat(), platform=platform.platform(),
                  rss_collector=control.prepare_rss(dest))
    with (dest / 'samples.jsonl').open('x') as partial:
        for round_id, backend, mode, name, variant in jobs(rounds, inputs):
            wire, expected = data[name]
            sample = {'round': round_id, 'backend': backend, 'mode': mode, 'input': name, 'variant': variant,
                      'metrics': timed(dest, variant, backend, mode, wire, expected, tools)}
            partial.write(json.dumps(sample) + '\n')
            partial.flush()
            record['samples'].append(sample)
    wire, expected = data['large']
    for round_id in range(rss_rounds):
        for backend in BACKENDS:
            for variant in (VARIANTS if round_id % 2 == 0 else VARIANTS[::-1]):
                record['rss'].append({'round': round_id, 'backend': backend, 'variant': variant,
                                      'kib': rss(dest, variant, backend, wire, expected, tools)})
    for round_id in range(trace_rounds):
        for mode in BACKENDS['direct-wasm']:
            for variant in (VARIANTS if round_id % 2 == 0 else VARIANTS[::-1]):
                record['inlining'].append({'round': round_id, 'mode': mode, 'variant': variant,
                                           'counts': inlining(dest, variant, mode, wire, expected, tools)})
    control.check_rss_collector(record['rss_collector'])
    record['rss_method'] = {'method': RSS_METHOD, 'unit': 'KiB', 'input': 'large',
                            'scope': 'whole process, Node included; not live heap', 'separate_from_timing': True}
    assert_unchanged(dest, record)
    record['post_hashes_verified'] = True
    record['summaries'] = summaries(record['samples'], inputs)
    write(dest / 'raw.json', record)
    (dest / 'report.md').write_text(render(record))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = parser.add_subparsers(dest='phase', required=True)
    counts = sub.add_parser('counts', help='clock-free structural counts for source trees or refs')
    counts.add_argument('sources', nargs='+', help='directory or git ref')
    counts.add_argument('--input', default='large', choices=('small', 'medium', 'large'))
    for name in ('verify', 'run'):
        phase = sub.add_parser(name)
        phase.add_argument('--baseline', required=True, help='git ref or directory')
        phase.add_argument('--candidate', required=True, help='git ref or directory')
        phase.add_argument('--output-dir', type=Path, required=True)
        phase.add_argument('--no-counts', action='store_true', help='skip the slow interpreter counters')
        phase.add_argument('--counts-input', default='large', choices=('small', 'medium', 'large'))
        if name == 'run':
            phase.add_argument('--samples', type=int, default=5, help='paired rounds')
            phase.add_argument('--inputs', nargs='+', default=['large'], choices=('small', 'medium', 'large'))
            phase.add_argument('--rss-samples', type=int, default=3)
            phase.add_argument('--trace-samples', type=int, default=2)
    args = parser.parse_args(argv)
    if args.phase == 'counts':
        result = {}
        with tempfile.TemporaryDirectory() as directory:
            for index, spec in enumerate(args.sources):
                tree = Path(spec) if Path(spec).is_dir() else None
                if tree is None:
                    tree = Path(directory) / str(index)
                    snapshot(spec, tree)
                result[spec] = structural_counts(tree.resolve(), args.input)['summary']
        print(json.dumps(result, indent=2))
        return
    node = shutil.which('node')
    if not node:
        parser.error('Node is required for Direct Wasm')
    if args.phase == 'run':
        if min(args.samples, args.rss_samples, args.trace_samples) < 1:
            parser.error('sample counts must be at least 1')
        if not sys.platform.startswith('linux') or not hasattr(os, 'wait4'):
            parser.error('peak RSS requires Linux wait4')
    dest = args.output_dir.resolve()
    if dest.exists() and any(dest.iterdir()):
        parser.error('output directory must be new or empty')
    dest.mkdir(parents=True, exist_ok=True)
    tools = {'node': node}
    record = prepare(dest, {'baseline': args.baseline, 'candidate': args.candidate}, tools,
                     counts=not args.no_counts, input_name=args.counts_input)
    print(f"verified without clocks: {record['verified_calls']}", flush=True)
    if record['structural_counts']:
        print('\n'.join(counts_table(record['structural_counts'])), flush=True)
    if args.phase == 'run':
        measure(dest, record, tools, args.samples, args.inputs, args.rss_samples, args.trace_samples)
        print(f'{args.samples} paired rounds written to {dest / "report.md"}', flush=True)


if __name__ == '__main__':
    main()
