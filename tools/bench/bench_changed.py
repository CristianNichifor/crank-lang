#!/usr/bin/env python3
"""Run only the benchmarks that cover files changed between two trees.

    python3 tools/bench/bench_changed.py --base origin/dev                 # working tree
    python3 tools/bench/bench_changed.py --base origin/dev --candidate HEAD
    python3 tools/bench/bench_changed.py --base origin/dev --candidate-dir ../other --samples 5
    python3 tools/bench/bench_changed.py --base origin/dev --list           # selection only

Changed paths select suites (see SUITES). Every suite first runs one untimed
probe in each tree: it records deterministic evidence (artifact hashes,
executed Wasm instruction counts, IR fingerprints) and warms caches. Timed
probes then alternate base/candidate (ABBA) for --samples pairs. The table
reports medians and the median of per-pair candidate/base ratios.

--max-count-increase gates the executed cost, not the raw instruction count:

    cost = executed instructions + op_weight + (copy_bytes + fill_bytes) / 8

op_weight is the extra cost of the instructions a processor runs far slower
than an add: integer division and remainder (20 for i64, 12 for i32), f64
division and square root (8), the f32 forms (6), call_indirect (4) and
memory.grow (100). Everything else weighs 1. The table and its sources are
wasm_instruction_profile.OP_WEIGHTS. This checkout's profiler counts both
trees, so both are priced alike. The raw total stays in the report beside the
cost.

The programs suite also counts user-space instructions of the native release
build of each program on its medium input ("<workload> medium native executed
total"), with native_instruction_profile.py (perf_event_open, tools/icount.c).
These are raw counts, not weighted, gated by the same --max-count-increase;
run-to-run jitter is about 0.01%. Branches, branch-misses and minor page faults
are reported but not gated. The C port of each program, built at -O3 as in
benchmark_programs.py, is counted too and shown as "native/c-port
instructions"; it is not gated. Where perf_event_open is refused
(kernel.perf_event_paranoid > 2, containers, VMs without a virtual PMU) the
native rows are skipped with a "native counts unavailable: <reason>" line and
the gate does not fail.

The direct-wasm and clang-wasm suites also count programs (host start-up, printing,
channels, trait dispatch and byte replacement) over one whole run
of main with fixed stdin ("<label> <engine> executed total"), with
wasm_instruction_profile.run_main(), gated like the other executed costs.

Beside the totals, each native run and its C port are split per function
("<workload> medium gap <label> ..."), report only: the share of each function
group (native_instruction_profile.GAP_FUNCTIONS maps C port functions to
Crank functions) times the exact total. Shares come from perf record -e
instructions:u when perf is installed, else from perf_event_open IP sampling
(tools/isample.c, period ~4M instructions or a tenth of a short run, re-run
up to 50 times for about 1000 samples); the "native share" row states the
binomial standard error, about 1.5 percentage points at 1000 samples.

The compiler-throughput suite (only with --suites) counts user-space instructions of the
Python compiler per source line for check and for emitting C and Direct Wasm, base and
candidate on this machine; --max-compiler-increase gates it, a line added to
benchmarks/compiler-throughput/accepted.txt accepts a justified rise, --spread N shows the
repeatability. See docs/guides/ci.md.

Base trees are exported once per commit and base deterministic results are
cached per commit under outputs/bench-changed/. --cached-base reuses the last
timed base samples instead of re-running base (faster, but unpaired). This is a
local triage tool: confirm a result with the suite's own benchmark protocol.
"""
from __future__ import annotations

import argparse
import base64
import collections
from dataclasses import dataclass
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.bench.tree_layout import for_tree, in_tree

ROOT = Path(__file__).resolve().parents[2]
CACHE = ROOT / 'outputs' / 'bench-changed'
FORMAT = 'unified.bench-changed.v1'

# Compiler stages shared by every backend. A change here can move any compile
# phase, so it selects the compile suite and the IR-identity checks.
FRONTEND = ('crank_lang/frontend/*', 'crank_lang/semantics/*', 'crank_lang/ir/*',
            'crank_lang/incremental/checked_dependencies.py', 'crank_lang/incremental/generic_compact_replay.py',
            'crank_lang/incremental/liveness_sidecar.py', 'crank_lang/support/compiler_profile.py', 'crank.py', 'crank')
SESSION = ('crank_lang/incremental/*', 'tools/bench/benchmark_semantic_session.py',
           'tools/bench/benchmark_scalability.py', 'tools/bench/edit_support.py')
C_BACKEND = ('crank_lang/backends/c/*', 'crank_lang/backends/shared/backend_*.py', 'runtime/c/*')
DIRECT = ('crank_lang/backends/direct_wasm/*', 'crank_lang/backends/shared/wasm_binary.py', 'runtime/js/*', 'tools/profiling/wasm_instruction_profile.*')
CORE = ('core/*.crk',)
CONFIG = ('tools/bench/benchmark_config_arena*.py', 'tools/bench/config_arena_counters.py', 'benchmarks/config-arena/*',
          'examples/config-arena*')
PROGRAMS = ('tests/fixtures/task-file-read-group.crk', 'crank_lang/backends/direct_wasm/direct_wasm*.py', 'crank_lang/backends/c/backend.py',
            'crank_lang/backends/shared/backend_*.py', 'core/*', 'examples/*', 'benchmarks/programs/*',
            'applications/log_summary/*.crk', 'applications/config_check/*.crk', 'applications/kv/*',
            'tools/bench/benchmark_programs*', 'tools/profiling/wasm_instruction_profile.py',
            'crank_lang/tooling/native_instruction_profile.py', 'tools/icount.c', 'tools/isample.c')


def _git(*args, cwd=ROOT):
    return subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def _run(command, cwd, env=None, timeout=900):
    result = subprocess.run([str(part) for part in command], cwd=cwd, capture_output=True, text=True,
                            env={**os.environ, **(env or {})}, timeout=timeout)
    if result.returncode:
        raise RuntimeError(f'{command[1] if len(command) > 1 else command[0]} failed '
                           f'({result.returncode}) in {cwd}:\n{result.stderr[-2000:]}')
    return result


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:16]


# ---------------------------------------------------------------- probes

def _profile_build(tree, work, source, flags, label):
    out = work / label
    shutil.rmtree(out, ignore_errors=True)
    profile = work / f'{label}.profile.json'
    profile.unlink(missing_ok=True)
    started = time.perf_counter_ns()
    _run([sys.executable, 'crank', 'build', source, *flags, '-o', out], tree,
         env={'UNI_COMPILER_PROFILE': str(profile)})
    wall = (time.perf_counter_ns() - started) / 1e6
    record = json.loads(profile.read_text())
    if record.get('status') != 'complete':
        raise RuntimeError(f'incomplete compiler profile for {label}')
    phases = {}
    for event in record['events']:
        phases[event['phase']] = phases.get(event['phase'], 0) + event['exclusive_ns'] / 1e6
    return out, wall, phases


COMPILE_PHASES = ('resolution', 'parse', 'checking', 'lower', 'specialization', 'ownership',
                  'liveness', 'origins', 'drop insertion', 'IR verification', 'emission',
                  'Direct Wasm emission')
COMPILE_WORKLOAD = 'examples/compiler-workload/main.crk'


def probe_compile(tree, work):
    timed, static = {}, {}
    for label, flags, files in (
            ('direct', ('--target', 'wasm', *program_engines(tree)['direct']), ('module.wasm',)),
            ('native', ('--target', 'native', '--native-artifact', 'exe'), ('module.c', 'module.h'))):
        out, wall, phases = _profile_build(tree, work, COMPILE_WORKLOAD, flags, label)
        timed[f'{label} build wall ms'] = wall
        for phase in COMPILE_PHASES:
            if phase in phases:
                timed[f'{label} {phase} ms'] = phases[phase]
        for name in files:
            static[f'{label} {name}'] = _sha(out / name)
    return timed, static


EDIT_LINES, EDIT_MODULES = 10_000, 40
EDIT_SCENARIOS = ('cold', 'unchanged', 'leaf-body')


def probe_edit_reuse(tree, work):
    """One persistent-session worker from the tree's own semantic benchmark.

    The generated sources' absolute paths reach the IR, so both arms share one
    workload directory; a per-arm directory would make every fingerprint differ.
    """
    for stale in ('edit.request.json', 'edit.response.json'):
        (work / stale).unlink(missing_ok=True)
    request, response = work / 'edit.request.json', work / 'edit.response.json'
    request.write_text(json.dumps({
        'mode': 'measure', 'arm': 'session', 'work_dir': str(work.parent / 'shared-workload'),
        'workload': {'name': 'small', 'requested_lines': EDIT_LINES, 'modules': EDIT_MODULES},
        'scenarios': list(EDIT_SCENARIOS), 'fingerprint_ir': True}))
    # Each tree supplies its own strict launcher. Before the bootstrap
    # split, semantic_session.py was the only launcher for that worker.
    launcher = in_tree(tree, 'crank_lang/incremental/compiler_bootstrap.py')
    if not launcher.is_file():
        launcher = in_tree(tree, 'crank_lang/incremental/semantic_session.py')
    _run([sys.executable, '-I', '-S', launcher, in_tree(tree, 'tools/bench/benchmark_semantic_session.py'),
          '_worker', request, response], tree)
    record = json.loads(response.read_text())
    timed, static = {}, {}
    for sample in record['samples']:
        timed[f"session {sample['scenario']} ms"] = sample['duration_ns'] / 1e6
        static[f"{sample['scenario']} IR"] = sample['ir_sha256'][:16]
        cache = sample.get('cache_after') or {}
        static[f"{sample['scenario']} cache hits/misses"] = f"{cache.get('hits')}/{cache.get('misses')}"
    return timed, static


BORROWING = 'benchmarks/borrowing/main.crk'
INSN_KEYS = ('total', 'op_weight', 'call', 'frame_setup', 'load', 'store', 'local', 'trap_guard', 'copy_bytes', 'fill_bytes')
# memory.copy and memory.fill count as one instruction whatever their size, so
# the raw total rewards replacing inline loads and stores with bulk calls and
# punishes the reverse. The gated cost charges every 8 bytes they move as one
# more instruction: one i64 load/store pair, the widest scalar access, moves 8
# bytes, so the weight prices a bulk operation like the inline code it stands for.
BYTES_PER_INSTRUCTION = 8
# The raw total also counts a division like an add. op_weight is the extra cost
# of the dear instructions (wasm_instruction_profile.OP_WEIGHTS), so the gate
# does not read "two shifts replaced by one division" as a win. Both arms are
# counted by this checkout's profiler, so one weight table prices both.
PROFILER = ROOT / 'tools/profiling/wasm_instruction_profile.py'


def executed_cost(total, op_weight, copy_bytes, fill_bytes):
    """Weighted instructions plus bulk-memory bytes at BYTES_PER_INSTRUCTION; None if a part is missing."""
    if None in (total, op_weight, copy_bytes, fill_bytes):
        return None
    return round(total + op_weight + (copy_bytes + fill_bytes) / BYTES_PER_INSTRUCTION, 3)


# Builds with the measured tree's compiler and runs its runner and runtime;
# only the instrumenter and its counting rules come from this checkout.
INSN_HELPER = r'''
import importlib.util, json, sys
from pathlib import Path
tree, gate_path, source, engine = Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
sys.path.insert(0, str(tree))
from tools.profiling import wasm_instruction_profile as profile
spec = importlib.util.spec_from_file_location('gate_profile', gate_path)
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)
gate.direct_module, gate.clang_module, gate.RUNNER = profile.direct_module, profile.clang_module, profile.RUNNER
rows = gate.profile_source(Path(source), 'verify', 0, 1024, (engine,))[engine]['rows']
print(json.dumps({key: float(value) for key, value in gate.totals(rows).items()}))
'''
NODE_RUNNER = r"""
import {readFileSync} from 'node:fs';
import {pathToFileURL} from 'node:url';
const [runtime, file, name, arg, warmupText, callText] = process.argv.slice(2);
const {instantiate} = await import(pathToFileURL(runtime).href);
const guest = await instantiate(new WebAssembly.Module(readFileSync(file)), () => {}, {
  read() { throw new Error('unexpected read'); }, write() { throw new Error('unexpected write'); }});
const call = guest.exports[name];
let value, times = [];
for (let i = 0; i < Number(warmupText) + Number(callText); i++) {
  const start = performance.now();
  const result = String(BigInt.asUintN(64, BigInt(call(BigInt(arg)))));
  const elapsed = performance.now() - start;
  if (value !== undefined && result !== value) throw new Error('unstable result');
  value = result;
  if (i >= Number(warmupText)) times.push(elapsed);
}
times.sort((a, b) => a - b);
console.log(JSON.stringify({value, guest_ms: times[times.length >> 1]}));
"""


def _instructions(tree, work, engine):
    helper = work / 'instructions_helper.py'
    helper.write_text(for_tree(INSN_HELPER, tree))
    totals = json.loads(_run([sys.executable, helper, tree, PROFILER, BORROWING, engine], tree).stdout)
    found = {f'{engine} executed {key}': round(totals[key], 3) for key in INSN_KEYS if key in totals}
    cost = executed_cost(*(totals.get(key) for key in ('total', 'op_weight', 'copy_bytes', 'fill_bytes')))
    if cost is not None:
        found[f'{engine} executed cost'] = cost
    return found


def _guest_time(tree, work, engine, flags, function='benchmark', arg=10_000):
    out = work / f'borrowing-{engine}'
    if not (out / 'module.wasm').exists():
        _run([sys.executable, 'crank', 'build', BORROWING, '--target', 'wasm', *flags, '-o', out], tree)
    # Each tree names its exports itself: older ones put uni_ before the name.
    symbol = json.loads((out / 'module.json').read_text())[function]['symbol']
    # Clang embeds the build directory in the module, so compare its emitted C.
    identity = out / ('module.c' if engine == 'clang' else 'module.wasm')
    runner = work / 'guest-runner.mjs'
    runner.write_text(NODE_RUNNER)
    # The candidate's checked runtime glue runs both trees' modules, so only
    # the module bytes differ between the two arms.
    result = _run(['node', runner, ROOT / 'runtime/js/wasm-runtime.mjs', out / 'module.wasm', symbol, arg, 3, 7], tree)
    record = json.loads(result.stdout)
    return record['guest_ms'], record['value'], _sha(identity)


def probe_direct_wasm(tree, work):
    timed, static = {}, {}
    guest, value, digest = _guest_time(tree, work, 'direct', program_engines(tree)['direct'])
    timed['direct borrowing guest ms'] = guest
    static.update({'direct module.wasm': digest, 'direct borrowing result': value})
    static.update(_instructions(tree, work, 'direct'))
    static.update(_main_instructions(tree, work, 'direct'))
    return timed, static


def probe_clang_wasm(tree, work):
    timed, static = {}, {}
    guest, value, digest = _guest_time(tree, work, 'clang', ())
    timed['clang borrowing guest ms'] = guest
    static.update({'clang module.c': digest, 'clang borrowing result': value})
    static.update(_instructions(tree, work, 'clang'))
    static.update(_main_instructions(tree, work, 'clang'))
    return timed, static


PROGRAM_WORKLOADS = ('expressions', 'packets', 'nbody', 'binary-trees', 'word-count', 'identifier-intern', 'read-input', 'json', 'sort', 'group-by', 'fmt-ints', 'fmt-mixed',
                     'typed-errors', 'log-summary', 'config-check', 'kv', 'random', 'split-once', 'random-fill',
                     'reading-queue', 'task-read-group')
PROGRAM_SIZES = ('small', 'medium')
PROGRAM_ENGINES = {'direct': ('--wasm-backend', 'direct', '--release'), 'clang': ('--release',)}


def program_engines(tree):
    """PROGRAM_ENGINES for a tree; Direct Wasm had no --release before debug
    modules reported traps, and its only build was today's release one."""
    cli = tree / 'crank.py'
    if cli.exists() and 'does not support --release' not in cli.read_text():
        return PROGRAM_ENGINES
    return {**PROGRAM_ENGINES, 'direct': ('--wasm-backend', 'direct')}


# Shared by the helpers below: counts of one run_main() profile under KEY.
MAIN_COUNTS = r'''
def tree_runtime(tree):
    """The measured tree's own JavaScript host; old trees keep it in the root."""
    return next(path for path in (tree / 'runtime/js/wasm-runtime.mjs', tree / 'wasm-runtime.mjs') if path.exists())


def main_counts(profile, key, run):
    rows = profile.whole_run(run)
    summary = {name: int(value) for name, value in profile.totals(rows).items()}
    total, weight = summary['total'], summary['op_weight']
    copied, filled = summary['copy_bytes'], summary['fill_bytes']
    return {f'{key} executed total': total, f'{key} executed op_weight': weight,
            f'{key} executed copy_bytes': copied, f'{key} executed fill_bytes': filled,
            f'{key} executed cost': round(total + weight + (copied + filled) / BYTES_PER_INSTRUCTION, 3),
            f'{key} result': f"{run['status']} {run['stdout'].decode(errors='replace')[:24].strip()}"}
'''
# Runs inside the measured tree, so each arm uses its own inputs, oracle,
# compiler and runtime; this checkout's instrumenter counts both arms.
PROGRAM_HELPER = r'''
import importlib.util, json, subprocess, sys
from pathlib import Path
tree, work, sizes, engines = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3].split(','), json.loads(sys.argv[4])
sys.path.insert(0, str(tree))
from tools.bench import benchmark_programs as programs
spec = importlib.util.spec_from_file_location('gate_profile', sys.argv[6])
profile = importlib.util.module_from_spec(spec)
spec.loader.exec_module(profile)
MAIN_COUNTS_CODE
result = {}
for workload in sys.argv[5].split(','):
    # A workload the measured tree predates has no count to compare yet.
    if workload not in programs.GENERATORS:
        continue
    cases = {case.name: case for case in programs.GENERATORS[workload]()}
    for engine, flags in engines.items():
        out = work / f'{workload}-{engine}'
        if not (out / 'module.wasm').exists():
            built = subprocess.run([sys.executable, 'crank', 'build',
                                    str(programs.source_path(workload)), '--target',
                                    'wasm', *flags, '-o', str(out)], cwd=tree, capture_output=True, timeout=600)
            # A base that cannot build a workload (broken base, not this change)
            # has no count to compare, like a workload the base predates.
            if built.returncode and work.name == 'base':
                print(f'base cannot build {workload}/{engine}; not compared', file=sys.stderr)
                continue
            built.check_returncode()
        binary = (out / 'module.wasm').read_bytes()
        for size in sizes:
            case = cases[size]
            try:
                # A case of a tree from before arguments and files has neither.
                hosted = {'args': getattr(case, 'args', ()), 'files': getattr(case, 'files', ())}
                run = profile.run_main(binary, case.data, runtime=tree_runtime(tree), **{k: v for k, v in hosted.items() if v})
            except RuntimeError as error:
                raise SystemExit(f'{workload}/{size}/{engine}: {str(error)[-2000:]}')
            if (run['status'], run['stdout']) != (case.status, case.stdout) or run['consumed'] != len(case.data):
                raise SystemExit(f'{workload}/{size}/{engine}: output differs from the oracle')
            result.update(main_counts(profile, f'{workload} {size} {engine}', run))
print(json.dumps(result))
'''
# Programs counted over one whole run of main with
# fixed stdin and exact stdout. Older trees without a fixture have no cost
# for it. Each fixture is compared to itself across revisions, never to a
# different payload or dispatch mode in the same revision.
MAIN_WORKLOADS = (
    ('bounded-streaming', 'benchmarks/bounded-streaming/main.crk', b'one\ntwo\n' * 128 + b'end', b'256 1027\n'),
    ('host-startup', 'examples/utf8-echo.crk', b'', b''),
    ('print-numbers', 'examples/numeric.crk', b'',
     b'square(12) = 144.0\nsum_to(100) = 5050\nclamp(20, 0, 10) = 10.0\n'),
    ('regex-replace', 'benchmarks/regex-replace/main.crk', b'', b'2584\n'),
    ('regex-replace-limit', 'benchmarks/regex-replace-limit/main.crk', b'', b'2584\n'),
    ('worker-batch', 'tools/checks/wasm_thread_probe/spawn_batch.crk', b'', b''),
    ('worker-team', 'tests/fixtures/work-team.crk', b'', b''),
    ('worker-float', 'tools/checks/wasm_thread_probe/spawn_float.crk', b'', b''),
    ('channel-scalar', 'tests/pass/sync-channel-tasks.crk', b'', b'2016\n'),
    ('channel-record', 'tests/pass/sync-channel-records.crk', b'', b'2016\n'),
    ('channel-multi-record', 'tests/pass/sync-channel-multi-records.crk', b'', b'2016\n'),
    ('channel-multi-block', 'tests/pass/sync-channel-multi-blocks.crk', b'', b'42\n'),
    ('channel-multi', 'tests/pass/sync-channel-multi.crk', b'', b'42\n'),
    ('channel-shared', 'tests/pass/sync-channel-shared.crk', b'', b'42\n'),
    ('channel-shared-records', 'tests/pass/sync-channel-shared-records.crk', b'', b'42\n'),
    ('channel-shared-blocks', 'tests/pass/sync-channel-shared-blocks.crk', b'', b'42\n'),
    ('channel-block', 'tests/pass/sync-channel-blocks.crk', b'', b'18336\n'),
    ('dyn-choice', 'tests/pass/dyn-choice.crk', b'', b'16\n'),
    ('dyn-exclusive-field', 'tests/pass/dyn-exclusive-field.crk', b'', b'15\n'),
    ('dyn-loan', 'tests/pass/dyn-loan.crk', b'', b'22\n'),
    ('dyn-multiple', 'tests/pass/dyn-multiple.crk', b'', b'21\n'),
    ('dyn-owner', 'tests/pass/dyn-owner.crk', b'', b'9\n8\n19\n'),
    ('dyn-projection', 'tests/pass/dyn-projection.crk', b'', b'24\n'),
    ('dyn-rebind', 'tests/pass/dyn-rebind.crk', b'', b'52\n'),
    ('dyn-slice', 'tests/pass/dyn-slice.crk', b'', b'109\n'),
    ('dyn-upcast', 'tests/pass/dyn-upcast.crk', b'', b'21\n'),
    ('dyn-field', 'tests/pass/dyn-field.crk', b'', b'14\n'),
    ('dyn-return', 'tests/pass/dyn-return.crk', b'', b'15\n'),
    ('dyn-mutable', 'tests/pass/dyn-mutable.crk', b'', b'42\n'),
    ('dyn-record-result', 'tests/pass/dyn-record-result.crk', b'', b'345\n5\n-2\n-3\n5 0\n'),
    ('dyn-nested-record', 'tests/pass/dyn-nested-record.crk', b'', b'73\n-1\n37 0\n'),
    ('dyn-nested-result', 'tests/pass/dyn-nested-result.crk', b'', b'4294967299 4294967301 0\n'),
    ('owning-box', 'tests/pass/owning-box.crk', b'', b'7 4\n'),
    ('arena-transfer', 'tests/pass/arena-transfer.crk', b'', b'0\n'),
    ('error-trace', 'tests/pass/error-trace.crk', b'',
     b'-1 2 false\nparse error-trace.crk:14:47 Parse.Invalid\nread error-trace.crk:22:46 Load.Invalid\n'),
    ('dyn-fallible', 'tests/pass/dyn-fallible.crk', b'', b'5\n25\n-2\n-3\n-3\n-7 0\n'),
    ('data-bounds', 'tests/pass/generic-data-bounds.crk', b'', b'Slot(i32).Some(7)\n'),
    ('derived-describe', 'tests/pass/traits-derived-describe.crk', b'', b'45\n'),
    ('generic-equal', 'tests/pass/traits-derived-generic-equal.crk', b'', b'true false true\ntrue\n'),
    ('generic-enum', 'tests/pass/traits-derived-generic-enum.crk', b'', b'true 589695606866860925 16943872312301587524\n'),
    ('generic-order', 'tests/pass/traits-derived-generic-order.crk', b'', b'true false true\n'),
)
MAIN_SOURCES = tuple(source for _, source, _, _ in MAIN_WORKLOADS) + ('tests/pass/support/derived_generic_order.crk', 'tests/pass/support/derived_generic_enum.crk')
MAIN_HELPER = r'''
import base64, importlib.util, json, subprocess, sys
from pathlib import Path
tree, work, engine, flags, workloads = (Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], json.loads(sys.argv[4]),
                                        json.loads(sys.argv[5]))
sys.path.insert(0, str(tree))
spec = importlib.util.spec_from_file_location('gate_profile', sys.argv[6])
profile = importlib.util.module_from_spec(spec)
spec.loader.exec_module(profile)
MAIN_COUNTS_CODE
result = {}
for label, source, stdin, expected in workloads:
    if not (tree / source).exists():
        continue
    out = work / f'main-{label}-{engine}'
    if not (out / 'module.wasm').exists():
        subprocess.run([sys.executable, 'crank', 'build', source,
                        '--target', 'wasm', *flags, '-o', str(out)],
                       cwd=tree, check=True, capture_output=True, timeout=600)
    data = base64.b64decode(stdin)
    run = profile.run_main((out / 'module.wasm').read_bytes(), data, runtime=tree_runtime(tree))
    if (run['status'], run['stdout'], run['consumed']) != (0, base64.b64decode(expected), len(data)):
        raise SystemExit(f"{label}/{engine} unexpected main result: status {run['status']}, "
                         f"consumed {run['consumed']}, stdout {run['stdout'][:160]!r}")
    result.update(main_counts(profile, f'{label} {engine}', run))
print(json.dumps(result))
'''


def _helper(text):
    """Helper source with the shared counting code and this checkout's byte weight inlined."""
    return (text.replace('MAIN_COUNTS_CODE', MAIN_COUNTS)
            .replace('BYTES_PER_INSTRUCTION', str(BYTES_PER_INSTRUCTION)))


def _main_instructions(tree, work, engine, workloads=MAIN_WORKLOADS):
    """Executed instructions of one whole run of each MAIN_WORKLOADS program."""
    helper = work / f'main_helper_{engine}.py'
    helper.write_text(for_tree(_helper(MAIN_HELPER), tree))
    encoded = [(label, source, base64.b64encode(stdin).decode(), base64.b64encode(expected).decode())
               for label, source, stdin, expected in workloads]
    result = _run([sys.executable, helper, tree, work, engine, json.dumps(program_engines(tree)[engine]),
                   json.dumps(encoded), PROFILER], tree, timeout=1800)
    return json.loads(result.stdout)


NATIVE_PROGRAM_SIZES = ('medium',)
# Native release builds and the -O3 C ports, counted with this checkout's
# native_instruction_profile (perf_event_open), run inside the measured tree.
NATIVE_PROFILER = ROOT / 'crank_lang/tooling/native_instruction_profile.py'
NATIVE_HELPER = r'''
import importlib.util, json, shutil, subprocess, sys, tempfile
from pathlib import Path
tree, work, sizes = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3].split(',')
sys.path.insert(0, str(tree))
from tools.bench import benchmark_programs as programs
spec = importlib.util.spec_from_file_location('gate_native_profile', sys.argv[5])
profile = importlib.util.module_from_spec(spec)
spec.loader.exec_module(profile)
clang = shutil.which('clang')
result = {}


def count_case(program, case):
    """One counted run; a case with arguments or files runs in a new folder that holds the files."""
    args, files = getattr(case, 'args', ()), getattr(case, 'files', ())
    if not args and not files:
        return profile.count(program, case.data)
    with tempfile.TemporaryDirectory() as folder:
        for name, content in files:
            (Path(folder) / name).write_bytes(content)
        return profile.count(program, case.data, args=args, cwd=folder)


def gap(workload, size, case, out, c_program):
    """Per-function estimates of the native run against the C port; report only."""
    if getattr(case, 'args', ()) or getattr(case, 'files', ()):
        return {f'{workload} {size} gap': 'unavailable: the sampler gives a program no arguments and no files'}
    try:
        sides, methods = [], []
        for program in (out / 'program', c_program):
            total = profile.count(program, case.data)['instructions']
            shares, samples, method = profile.function_shares(program, case.data, total)
            sides.append((shares, samples, total))
            methods.append(method)
        rows = profile.gap_rows(workload, sides[0], sides[1], profile.crank_symbols(out / 'module.ir.json'))
    except Exception as error:
        return {f'{workload} {size} gap': f'unavailable: {error}'}
    found = {f'{workload} {size} gap sampling': f'native: {methods[0]}; C port: {methods[1]}'}
    for label, estimate, c_estimate, ratio, error in rows:
        prefix = f'{workload} {size} gap {label}'
        found[f'{prefix} native estimate'] = estimate
        found[f'{prefix} c-port estimate'] = c_estimate
        found[f'{prefix} native/c-port'] = ratio
        found[f'{prefix} native share'] = f'{estimate / sides[0][2]:.1%} +-{error:.1%}'
    return found

for workload in sys.argv[4].split(','):
    if workload not in programs.GENERATORS:  # added after this tree
        continue
    cases = {case.name: case for case in programs.GENERATORS[workload]()}
    out = work / f'{workload}-native'
    if not (out / 'program').exists():
        built = subprocess.run([sys.executable, 'crank', 'build',
                                    str(programs.source_path(workload)), '--target',
                                'native', '--release', '-o', str(out)], cwd=tree, capture_output=True, timeout=600)
        if built.returncode and work.name == 'base':  # see the Wasm helper
            print(f'base cannot build {workload}/native; not compared', file=sys.stderr)
            continue
        built.check_returncode()
    port = tree / 'benchmarks/programs' / workload / 'main.c'
    c_program = work / f'{workload}-c' / 'program'
    if clang and port.exists() and not c_program.exists():
        c_program.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run([clang, '-std=c11', '-O3', '-g', str(port), '-o', str(c_program), '-lm'],
                       check=True, capture_output=True, timeout=600)
    for size in sizes:
        case = cases[size]
        arms = [('native', out / 'program')] + ([('c-port', c_program)] if c_program.exists() else [])
        for arm, program in arms:
            counted = count_case(program, case)
            if (counted['status'], counted['stdout']) != (case.status, case.stdout):
                raise SystemExit(f'{workload}/{size}/{arm}: output differs from the oracle')
            if arm == 'native':
                result[f'{workload} {size} native executed total'] = counted['instructions']
                for event in ('branches', 'branch-misses', 'minor-faults'):
                    if event in counted:
                        result[f'{workload} {size} native {event}'] = counted[event]
                result[f'{workload} {size} native result'] = f"{counted['status']} {counted['stdout'].decode()[:24].strip()}"
            else:
                result[f'{workload} {size} c-port instructions'] = counted['instructions']
                native = result[f'{workload} {size} native executed total']
                result[f'{workload} {size} native/c-port instructions'] = round(native / counted['instructions'], 3)
        if len(arms) == 2:
            result.update(gap(workload, size, case, out, c_program))
print(json.dumps(result))
'''


def native_availability():
    """(True, '') when native instruction counts work on this machine, else (False, reason)."""
    sys.path.insert(0, str(ROOT))
    try:
        from crank_lang.tooling import native_instruction_profile
    finally:
        sys.path.pop(0)
    return native_instruction_profile.available()


def probe_native_programs(tree, work, workloads=PROGRAM_WORKLOADS, sizes=NATIVE_PROGRAM_SIZES):
    """User-space instructions of native release runs (gated) and of the C ports (not gated)."""
    ok, reason = native_availability()
    if not ok:
        print(f'native counts unavailable: {reason}', flush=True)
        return {'native counts': f'unavailable: {reason}'}
    helper = work / 'native_helper.py'
    helper.write_text(for_tree(NATIVE_HELPER, tree))
    result = _run([sys.executable, helper, tree, work, ','.join(sizes), ','.join(workloads), NATIVE_PROFILER],
                  tree, timeout=3600)
    return json.loads(result.stdout)


def probe_programs(tree, work, workloads=PROGRAM_WORKLOADS, sizes=PROGRAM_SIZES):
    """Executed Wasm instructions for one whole run of each program on fixed inputs (no timing)."""
    helper = work / 'programs_helper.py'
    helper.write_text(for_tree(_helper(PROGRAM_HELPER), tree))
    result = _run([sys.executable, helper, tree, work, ','.join(sizes), json.dumps(program_engines(tree)),
                   ','.join(workloads), PROFILER], tree, timeout=3600)
    static = json.loads(result.stdout)
    static.update(probe_native_programs(tree, work, workloads))
    return {}, static


# Compiler throughput: user-space instructions of the Python compiler itself, per
# line of source it loads, for crank check and for emitting C and Direct Wasm.
# One process per count; the compiler never calls Clang here (C is emitted in
# process), so only Python runs under the counter. PYTHONHASHSEED is fixed;
# byte-code is cached under a per-tree prefix and warmed by one uncounted run of
# the same command, so a cold cache cannot charge compilation of the compiler's
# own modules to one side. No compiler cache is read: check and emission build
# from a fresh parse every time.
THROUGHPUT_SOURCES = (('small', 'examples/numeric.crk'),
                      ('application', 'applications/graph_analyzer/main.crk'),
                      ('imports', 'tests/pass/collection-imports.crk'))
THROUGHPUT_MODES = ('check', 'emit-c', 'emit-wasm')
THROUGHPUT_ENV = {'PYTHONHASHSEED': '0', 'PYTHONDONTWRITEBYTECODE': None, 'PYTHONUNBUFFERED': None,
                  'PYTHONOPTIMIZE': None, 'PYTHONMALLOC': None, 'PYTHONDEVMODE': None,
                  'PYTHONPROFILEIMPORTTIME': None, 'UNI_COMPILER_PROFILE': None}
THROUGHPUT_HELPER = r'''
import inspect, sys
from pathlib import Path
tree, mode, source, scratch = Path(sys.argv[1]), sys.argv[2], sys.argv[3], Path(sys.argv[4])
sys.path.insert(0, str(tree))
from crank_lang.frontend.modules import _compile_path_owned
checker, diagnostics, sources = _compile_path_owned(source)
assert not diagnostics, diagnostics[0].render(Path(source).read_text(), source)
checker.include_tests = False
if mode == 'lines':
    print(sum(1 for text in sources.values() for line in text.splitlines() if line.strip()))
elif mode == 'emit-c':
    from crank_lang.backends.c.backend import CBackend, emitted_profile
    emitter = CBackend(checker, profile=emitted_profile('hosted'), _owned_lowering=True)
    if hasattr(emitter, 'report_traps'):   # trees from before debug trap reports have none
        emitter.report_traps()
    text, manifest = emitter.generate()
    print(len(text))
elif mode == 'emit-wasm':
    from crank_lang.backends.direct_wasm.direct_wasm import build
    def recompile(implicit):
        return _compile_path_owned(source, implicit)[0]
    reports = {'trap_reports': True} if 'trap_reports' in inspect.signature(build).parameters else {}
    artifacts, _ = build(checker, scratch, _owned_lowering=True, recompile=recompile, **reports)
    print(sum(Path(path).stat().st_size for path in artifacts))
else:
    raise SystemExit('unknown mode ' + mode)
'''


def parse_cachegrind(text):
    """Executed instructions from a Valgrind log: the "I refs" line cachegrind prints without cache simulation."""
    found = re.search(r'I\s+refs:\s+([\d,]+)', text)
    if not found:
        raise RuntimeError('no "I refs" line in the Valgrind log:\n' + text[-1500:])
    return int(found.group(1).replace(',', ''))


def _fixed_layout():
    """The command prefix that turns address-space randomization off, or [] where it cannot be.

    Randomization changes which object hashes collide, which moves the count by
    up to 0.5%; without it the count repeats to 1e-6.
    """
    setarch = shutil.which('setarch')
    prefix = [setarch, platform.machine(), '-R'] if setarch else []
    return prefix if prefix and subprocess.run([*prefix, 'true']).returncode == 0 else []


def _count_valgrind(argv, cwd):
    # setarch stays outside: Valgrind does not follow an exec without
    # --trace-children=yes, and the setting is inherited. The counted modes start
    # no process of their own (a test holds that), so nothing else is missed.
    with tempfile.TemporaryDirectory(prefix='valgrind-') as scratch:
        log = Path(scratch) / 'log'
        run = subprocess.run([*_fixed_layout(), 'valgrind', '--tool=cachegrind', '--cache-sim=no', '--trace-children=no',
                              f'--cachegrind-out-file={scratch}/cachegrind.out', f'--log-file={log}', *argv],
                             cwd=cwd, capture_output=True, timeout=1800)
        text = log.read_text() if log.exists() else ''
    if run.returncode:
        raise RuntimeError(f'valgrind run failed ({run.returncode}): {text[-1500:]}{run.stderr.decode(errors="replace")[-500:]}')
    return parse_cachegrind(text)


def _count_perf(argv, cwd):
    sys.path.insert(0, str(ROOT))
    try:
        from crank_lang.tooling import native_instruction_profile as profile
    finally:
        sys.path.pop(0)
    argv = [*_fixed_layout(), *argv]
    found = profile.count(argv[0], args=argv[1:], cwd=cwd)
    if found['status']:
        raise RuntimeError(f'counted run failed ({found["status"]}): {argv}')
    return found['instructions']


_COUNTER = {}
COUNTER_REQUEST = 'auto'   # set from --counter


def choose_counter(requested=None):
    """(name, count(argv, cwd)): perf_event_open when it counts, else Valgrind, else the run fails.

    Chosen once per process, so base and candidate always use the same counter.
    A kernel that opens the counter but reads zero (a VM without a PMU) is refused.
    """
    requested = requested or COUNTER_REQUEST
    if requested in _COUNTER:
        return _COUNTER[requested]
    reasons = []
    if requested in ('auto', 'perf'):
        ok, reason = native_availability()
        if ok:
            try:
                if _count_perf([sys.executable, '-c', 'pass'], None) > 0:
                    _COUNTER[requested] = ('perf_event_open', _count_perf)
                    return _COUNTER[requested]
                reasons.append('perf_event_open counted 0 instructions')
            except (RuntimeError, OSError, subprocess.SubprocessError) as error:
                reasons.append(f'perf_event_open: {error}')
        else:
            reasons.append(f'perf_event_open: {reason}')
    if requested in ('auto', 'valgrind'):
        if shutil.which('valgrind'):
            _COUNTER[requested] = ('valgrind cachegrind (no cache simulation)', _count_valgrind)
            return _COUNTER[requested]
        reasons.append('valgrind is not installed')
    raise SystemExit('compiler-throughput: no instruction counter works (' + '; '.join(reasons) + ')')


def _throughput_run(count, tree, work, mode, source):
    """One compiler process under the fixed environment: its stdout, or with COUNT its executed instructions."""
    saved = {name: os.environ.get(name) for name in (*THROUGHPUT_ENV, 'PYTHONPYCACHEPREFIX')}
    for name, value in {**THROUGHPUT_ENV, 'PYTHONPYCACHEPREFIX': str(work / 'pyc')}.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value
    try:
        if mode == 'check':
            command = ['crank', 'check', source]
        else:
            command = [work / 'throughput_helper.py', tree, mode, source, work / 'throughput-out']
        command = [str(part) for part in command]
        if count is None:
            return _run([sys.executable, *command], tree).stdout
        return count([sys.executable, *command], tree)
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


# Valgrind runs the compiler about 30 to 50 times slower than the processor, so
# it counts one source (all three modes) to keep the job short.
VALGRIND_LABELS = ('imports',)


def probe_compiler_throughput(tree, work, sources=None, modes=THROUGHPUT_MODES, counter=None):
    """Instructions per source line of the Python compiler, with the counter named in the evidence."""
    name, count = counter or choose_counter()
    if sources is None:
        sources = [item for item in THROUGHPUT_SOURCES if name.startswith('perf') or item[0] in VALGRIND_LABELS]
    print(f'compiler counter: {name}', flush=True)
    # Both arms run from one path: the count moves by up to 0.5% with the length
    # and spelling of the directory (string hashes decide dict and set layouts).
    probe = CACHE / 'compiler-probe'
    shutil.rmtree(probe, ignore_errors=True)
    probe.mkdir(parents=True)
    shutil.copytree(tree, probe / 'tree', symlinks=True, ignore=shutil.ignore_patterns(
        '.git', '.worktrees', 'outputs', '__pycache__', 'node_modules', '.pytest_cache', 'docs', 'selfhost'))
    tree, work = probe / 'tree', probe
    (work / 'throughput_helper.py').write_text(for_tree(THROUGHPUT_HELPER, tree))
    found = {'compiler counter': name}
    for label, source in sources:
        if not (Path(tree) / source).exists():
            continue
        lines = int(_throughput_run(None, tree, work, 'lines', source))
        found[f'{label} source lines'] = lines
        for mode in modes:
            _throughput_run(None, tree, work, mode, source)   # warm the byte-code cache
            instructions = _throughput_run(count, tree, work, mode, source)
            found[f'{label} {mode} compiler instructions'] = instructions
            found[f'{label} {mode} compiler instructions/line'] = round(instructions / lines, 1)
    return {}, found


@dataclass(frozen=True)
class Suite:
    paths: tuple
    probe: object = None
    about: str = ''
    timed: bool = True
    on_request: bool = False   # never selected by path, only by --suites


SUITES = {
    'compile': Suite(FRONTEND + SESSION + C_BACKEND + DIRECT + CORE, probe_compile,
                     'compiler phase profile, direct and native builds of the compiler workload'),
    'edit-reuse': Suite(FRONTEND + SESSION, probe_edit_reuse,
                        f'persistent session cold/unchanged/leaf-body, {EDIT_LINES} lines'),
    'direct-wasm': Suite(FRONTEND + DIRECT + CORE + MAIN_SOURCES, probe_direct_wasm,
                         'borrowing workload: Direct Wasm guest time and executed instructions; '
                         'main runs of MAIN_WORKLOADS'),
    'clang-wasm': Suite(FRONTEND + C_BACKEND + CORE + MAIN_SOURCES, probe_clang_wasm,
                        'borrowing workload: Clang Wasm guest time and executed instructions; '
                        'main runs of MAIN_WORKLOADS'),
    'programs': Suite(PROGRAMS, probe_programs,
                      'program benchmarks, small and medium: Direct and Clang Wasm executed instructions',
                      timed=False),
    'compiler-throughput': Suite(FRONTEND + SESSION + C_BACKEND + DIRECT + CORE, probe_compiler_throughput,
                                 'Python compiler instructions per source line: check, emit C, emit Direct Wasm',
                                 timed=False, on_request=True),
    'config-arena': Suite(CORE + CONFIG + DIRECT + C_BACKEND, None,
                          'benchmark_config_arena_ab.py run (its own oracle preflight and ABBA pairs)'),
}


def select(changed, wanted=None):
    names = [name for name, suite in SUITES.items()
             if not suite.on_request and any(fnmatch.fnmatchcase(path, pattern) for path in changed for pattern in suite.paths)]
    if wanted:
        unknown = set(wanted) - set(SUITES)
        if unknown:
            raise ValueError('unknown suite: ' + ', '.join(sorted(unknown)))
        names = [name for name in SUITES if name in wanted]
    return names


# ---------------------------------------------------------------- trees

def resolve(ref):
    return _git('rev-parse', '--verify', ref + '^{commit}').strip()


def export(commit):
    tree = CACHE / 'trees' / commit
    if not (tree / 'crank').exists():
        staging = Path(tempfile.mkdtemp(prefix=commit[:12] + '.', dir=tree.parent if tree.parent.mkdir(
            parents=True, exist_ok=True) is None else None))
        archive = subprocess.run(['git', 'archive', commit], cwd=ROOT, check=True, capture_output=True).stdout
        subprocess.run(['tar', '-x', '-C', staging], input=archive, check=True)
        shutil.rmtree(tree, ignore_errors=True)
        staging.rename(tree)
    return tree


def changed_files(base, candidate_commit=None, candidate_dir=None):
    if candidate_commit:
        return _git('diff', '--name-only', base, candidate_commit).split()
    cwd = candidate_dir or ROOT
    names = set(_git('diff', '--name-only', base, cwd=cwd).split())
    names.update(_git('ls-files', '--others', '--exclude-standard', cwd=cwd).split())
    return sorted(names)


def tool_identity():
    # A cached base counted by another profiler is not comparable.
    identity = {'python': sys.version.split()[0], 'native profiler': _sha(NATIVE_PROFILER),
                'wasm profiler': _sha(PROFILER), 'benchmark probes': _sha(__file__)}
    for name, args in (('node', ['--version']), ('clang', ['--version'])):
        try:
            identity[name] = subprocess.run([name, *args], capture_output=True, text=True).stdout.splitlines()[0]
        except (OSError, IndexError):
            identity[name] = None
    return identity


# ---------------------------------------------------------------- running

def _median(values):
    return statistics.median(values) if values else None


def run_suite(name, base_tree, cand_tree, base_commit, samples, cached_base, work, tools):
    suite = SUITES[name]
    cache_path = CACHE / 'results' / base_commit / f'{name}.json'
    cached = json.loads(cache_path.read_text()) if cache_path.exists() else None
    if cached and cached.get('tools') != tools:
        cached = None
    trees = {'base': base_tree, 'candidate': cand_tree}
    dirs = {arm: work / name / arm for arm in trees}
    for directory in dirs.values():
        shutil.rmtree(directory, ignore_errors=True)
        directory.mkdir(parents=True)
    static, timed = {}, {'base': [], 'candidate': []}
    reuse = cached_base and cached and cached.get('timed')
    arms = ('candidate',) if reuse else ('base', 'candidate')
    for arm in arms:   # untimed warm-up run; also yields deterministic evidence
        _, static[arm] = suite.probe(trees[arm], dirs[arm])
    if reuse:
        static['base'] = cached['static']
    for index in range(samples if suite.timed else 0):
        order = arms if index % 2 == 0 else tuple(reversed(arms))
        for arm in order:
            values, _ = suite.probe(trees[arm], dirs[arm])
            timed[arm].append(values)
    if reuse:
        timed['base'] = cached['timed']
    else:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps({'format': FORMAT, 'suite': name, 'tools': tools,
                                          'static': static['base'], 'timed': timed['base']}, indent=2) + '\n')
    rows = []
    for metric in (timed['candidate'][0] if timed['candidate'] else ()):
        base = [sample[metric] for sample in timed['base'] if metric in sample]
        cand = [sample[metric] for sample in timed['candidate']]
        paired = not reuse and len(base) == len(cand)
        ratios = [c / b for b, c in zip(base, cand) if b] if paired else []
        ratio = _median(ratios) if paired else (_median(cand) / _median(base) if base and _median(base) else None)
        rows.append({'suite': name, 'metric': metric, 'base': _median(base), 'candidate': _median(cand),
                     'ratio': ratio, 'pairs': len(ratios) if paired else 0})
    evidence = [{'suite': name, 'key': key, 'base': static['base'].get(key), 'candidate': value,
                 'same': static['base'].get(key) == value} for key, value in static['candidate'].items()]
    return rows, evidence


def run_config_arena(base_tree, cand_tree, samples, work):
    dest = work / 'config-arena'
    shutil.rmtree(dest, ignore_errors=True)
    _run([sys.executable, in_tree(cand_tree, 'tools/bench/benchmark_config_arena_ab.py'), 'run', '--baseline', base_tree, '--candidate', cand_tree,
          '--output-dir', dest, '--samples', samples, '--counts-input', CONFIG_COUNTS_INPUT, '--rss-samples', 1, '--trace-samples', 1],
         cand_tree, timeout=3600)
    record = json.loads((dest / 'raw.json').read_text())
    rows = []
    for item in record['summaries']:
        rows.append({'suite': 'config-arena', 'metric': f"{item['backend']} {item['mode']} {item['input']} {item['metric']}",
                     'base': item['baseline']['median'], 'candidate': item['candidate']['median'],
                     'ratio': (item.get('ratio') or {}).get('median'), 'pairs': item['pairs']})
    evidence = [{'suite': 'config-arena', 'key': 'oracle preflight (verified calls)',
                 'base': record.get('verified_calls'), 'candidate': record.get('verified_calls'), 'same': True}]
    return rows, evidence + config_counts_evidence(record.get('structural_counts') or {})


CONFIG_COUNTS_INPUT = 'small'   # interpreter counters are slow; small still exercises growth
CONFIG_COUNT_KEYS = ('entries', 'index_initial_buckets', 'index_growths', 'key_hashes', 'key_hashes_in_growth',
                     'utf8_validations_other', 'utf8_validated_bytes_other', 'key_bytes_copied',
                     'value_bytes_copied')


def config_counts_evidence(counts):
    """Clock-free structural counts the A/B harness records per variant, checked against its oracle."""
    if not counts:
        return []
    base = counts.get('baseline', {}).get('summary', {})
    cand = counts.get('candidate', {}).get('summary', {})
    name = (counts.get('candidate') or counts.get('baseline'))['input']
    return [{'suite': 'config-arena', 'key': f'{name} {key}', 'base': base.get(key), 'candidate': cand.get(key),
             'same': base.get(key) == cand.get(key)} for key in CONFIG_COUNT_KEYS if key in base or key in cand]


def _cell(value):
    if value is None:
        return '-'
    if isinstance(value, float):
        return f'{value:.3f}' if abs(value) < 1000 else f'{value:.0f}'
    return str(value).replace('\n', r'\n')


def render(rows, evidence):
    lines = [f"{'suite':<13} {'metric':<40} {'base':>10} {'cand':>10} {'cand/base':>9} {'pairs':>5}"]
    for row in rows:
        ratio = f"{row['ratio']:.3f}" if row['ratio'] is not None else '-'
        lines.append(f"{row['suite']:<13} {row['metric'][:40]:<40} {_cell(row['base']):>10} "
                     f"{_cell(row['candidate']):>10} {ratio:>9} {row['pairs']:>5}")
    if evidence:
        lines += ['', f"{'suite':<13} {'deterministic evidence':<40} {'base':>18} {'cand':>18}  same"]
        for item in evidence:
            lines.append(f"{item['suite']:<13} {item['key'][:40]:<40} {_cell(item['base'])[:18]:>18} "
                         f"{_cell(item['candidate'])[:18]:>18}  {'yes' if item['same'] else 'NO'}")
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--base', default='origin/dev', help='base git ref (default: origin/dev)')
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--candidate', help='candidate git ref (default: this working tree)')
    group.add_argument('--candidate-dir', type=Path, help='candidate source directory')
    parser.add_argument('--samples', type=int, default=3, help='timed pairs per suite (default: 3)')
    parser.add_argument('--suites', help='comma-separated suites, overriding path selection')
    parser.add_argument('--list', action='store_true', help='print the selection and exit')
    parser.add_argument('--exclude-suites', help='comma-separated suites to skip after selection')
    parser.add_argument('--markdown', type=Path, help='also write the report as Markdown to this path')
    parser.add_argument('--max-count-increase', type=float, metavar='PCT',
                        help='fail when an executed-instruction count rises by more than PCT percent')
    parser.add_argument('--max-compiler-increase', type=float, metavar='PCT',
                        help='fail when compiler instructions per source line rise by more than PCT percent '
                             f'(plus the percent the change adds to {ACCEPTED})')
    parser.add_argument('--max-compiler-total-increase', type=float, default=5.0, metavar='PCT',
                        help='with --max-compiler-increase, also fail when the compiler instructions of a whole '
                             'program rise by more than PCT percent (default 5, plus the accepted percent)')
    parser.add_argument('--no-native-counts', action='store_true',
                        help='with --max-count-increase, accept a programs run on a machine that cannot count '
                             'native instructions; without it such a run fails')
    parser.add_argument('--counter', choices=('auto', 'perf', 'valgrind'), default='auto',
                        help='instruction counter of the compiler-throughput suite: perf_event_open, '
                             'Valgrind, or auto (perf when it counts, else Valgrind, else fail)')
    parser.add_argument('--spread', type=int, metavar='N',
                        help='run the compiler-throughput probe N times on the candidate tree, print the spread and exit')
    parser.add_argument('--cached-base', action='store_true',
                        help='reuse cached base timings for this base commit (unpaired)')
    args = parser.parse_args(argv)
    if args.samples < 1:
        parser.error('--samples must be at least 1')
    base_commit = resolve(args.base)
    candidate_commit = resolve(args.candidate) if args.candidate else None
    candidate_dir = args.candidate_dir.resolve() if args.candidate_dir else (None if candidate_commit else ROOT)
    changed = changed_files(base_commit, candidate_commit, candidate_dir)
    wanted = [name.strip() for name in args.suites.split(',')] if args.suites else None
    names = select(changed, wanted)
    if args.exclude_suites:
        skipped = {name.strip() for name in args.exclude_suites.split(',')}
        names = [name for name in names if name not in skipped]
    print(f'base {args.base} ({base_commit[:12]}), candidate '
          f'{args.candidate or candidate_dir}; {len(changed)} changed files; suites: {", ".join(names) or "none"}')
    if args.list or not names:
        if args.markdown and not names:
            args.markdown.write_text('No benchmark suite covers the changed files.\n')
        for name in SUITES:
            print(f"  {'*' if name in names else ' '} {name:<13} {SUITES[name].about}")
        return 0
    global COUNTER_REQUEST
    COUNTER_REQUEST = args.counter
    if args.spread or 'compiler-throughput' in names:
        choose_counter()   # fail before any work when no counter works
    native_gate = args.max_count_increase is not None and not args.no_native_counts
    if native_gate and 'programs' in names:
        counted, reason = native_availability()
        if not counted:
            raise SystemExit(f'native counts unavailable: {reason}\n{NO_NATIVE_COUNTS}')
    base_tree = export(base_commit)
    cand_tree = export(candidate_commit) if candidate_commit else candidate_dir
    if args.spread:
        return print_spread(cand_tree, args.spread)
    tools = tool_identity()
    work = CACHE / 'work'
    load = os.getloadavg()
    started = time.monotonic()
    rows, evidence = [], []
    for name in names:
        print(f'running {name} ...', flush=True)
        if SUITES[name].probe is None:
            suite_rows, suite_evidence = run_config_arena(base_tree, cand_tree, max(args.samples, 1), work)
        else:
            suite_rows, suite_evidence = run_suite(name, base_tree, cand_tree, base_commit, args.samples,
                                                   args.cached_base, work, tools)
        rows += suite_rows
        evidence += suite_evidence
    allowances, accepted = accepted_increase(base_commit, cand_tree) if 'compiler-throughput' in names else ([], [])
    count_allowances, count_accepted = (accepted_counts(base_commit, cand_tree)
                                        if args.max_count_increase is not None else ({}, []))
    report = {'format': FORMAT, 'base': base_commit, 'compiler_accepted': accepted,
              'count_accepted': count_accepted, 'candidate': candidate_commit or str(candidate_dir),
              'changed': changed, 'suites': names, 'samples': args.samples, 'cached_base': args.cached_base,
              'loadavg_before': load, 'loadavg_after': os.getloadavg(), 'tools': tools,
              'elapsed_seconds': round(time.monotonic() - started, 1), 'rows': rows, 'evidence': evidence}
    (CACHE / 'last.json').write_text(json.dumps(report, indent=2) + '\n')
    print()
    print(render(rows, evidence))
    print(f"\nload average {load[0]:.1f} -> {report['loadavg_after'][0]:.1f}; "
          f"{report['elapsed_seconds']}s; {(CACHE / 'last.json').relative_to(ROOT)}")
    regressions = count_regressions(evidence, args.max_count_increase, count_allowances)
    regressions += compiler_regressions(evidence, args.max_compiler_increase, allowances,
                                        args.max_compiler_total_increase)
    if args.markdown:
        args.markdown.write_text(render_markdown(report, regressions))
    compiler_keys = (COMPILER_KEY, COMPILER_TOTAL_KEY)
    for item in regressions:
        rise = f" (+{(item['candidate'] / item['base'] - 1) * 100:.2f}%)" if item['key'].endswith(compiler_keys) else ''
        print(f"count regression: {item['suite']} {item['key']} {item['base']} -> {item['candidate']}{rise}")
    if any(item['key'].endswith(compiler_keys) for item in regressions):
        print(f'A justified rise is accepted by adding a line "PERCENT% reason" to {ACCEPTED} in the same pull request.')
    if any(not item['key'].endswith(compiler_keys) for item in regressions):
        print(f'An owner-approved rise is accepted by adding a line "PERCENT% [SUITE ROW] reason" to {COUNT_ACCEPTED} '
              'in the same pull request.')
    for line in count_accepted:
        print(f'count rise accepted by this change: {line}')
    wrong = results_differ(evidence)
    uncounted = native_gate and uncounted_native(names, evidence)
    if uncounted:
        print(NO_NATIVE_COUNTS)
    return 1 if wrong or regressions or uncounted else 0


NO_NATIVE_COUNTS = ('no native instruction count was compared, so --max-count-increase did not gate the native builds; '
                    'pass --no-native-counts where they are not expected')


ACCEPTED = 'benchmarks/compiler-throughput/accepted.txt'
COMPILER_KEY = ' compiler instructions/line'
COMPILER_TOTAL_KEY = ' compiler instructions'
ACCEPTED_SCOPE = re.compile(r'\[([^\]]*)\]')
COUNT_ACCEPTED = 'benchmarks/count-gate/accepted.txt'
COUNT_SUFFIXES = (' executed cost', ' executed total')


def _added_lines(base_commit, cand_tree, name):
    """Lines of the file NAME that the candidate adds to the base's copy, without blanks and # comments."""
    path = Path(cand_tree) / name
    now = path.read_text().splitlines() if path.exists() else []
    try:
        before = collections.Counter(_git('show', f'{base_commit}:{name}').splitlines())
    except subprocess.CalledProcessError:
        before = collections.Counter()
    added = []
    for line in now:
        if before[line] > 0:
            before[line] -= 1
        elif line.strip() and not line.startswith('#'):
            added.append(line)
    return added


def accepted_increase(base_commit, cand_tree):
    """([(scope, percent)], lines) a change accepts by adding lines "PERCENT% reason" to ACCEPTED.

    "PERCENT% [imports check total] reason" accepts the rise of one metric; any
    of the words may be left out, so [imports total] covers the three modes.
    Without brackets the line covers every metric. Only lines the candidate
    adds to the base's file count, so each rise is argued once, in the diff of
    the pull request that causes it.
    """
    words = {*(label for label, _ in THROUGHPUT_SOURCES), *THROUGHPUT_MODES, 'total', 'per-line'}
    allowances, added = [], []
    for line in _added_lines(base_commit, cand_tree, ACCEPTED):
        percent, _, reason = line.partition('%')
        try:
            value = float(percent)
        except ValueError:
            value = 0.0
        reason = reason.strip()
        found = ACCEPTED_SCOPE.match(reason)
        scope = frozenset(found[1].split()) if found else frozenset()
        if found:
            reason = reason[found.end():].strip()
        if value <= 0 or not reason:
            raise SystemExit(f'{ACCEPTED}: expected "PERCENT% reason" with a positive percent, got: {line!r}')
        if found and (not scope or scope - words):
            raise SystemExit(f'{ACCEPTED}: the brackets name a source, a mode, and total or per-line '
                             f'({", ".join(sorted(words))}), got: {line!r}')
        allowances.append((scope, value))
        added.append(line)
    return allowances, added


def compiler_allowance(key, allowances):
    """Percent the accepted lines add to the limit of one metric."""
    name = key.removesuffix(COMPILER_KEY).removesuffix(COMPILER_TOTAL_KEY)
    words = {*name.split(), 'per-line' if key.endswith(COMPILER_KEY) else 'total'}
    return sum(percent for scope, percent in allowances if scope <= words)


def compiler_regressions(evidence, limit, allowances=(), total_limit=None):
    """Compiler instructions that rose by more than their limit plus the accepted percent.

    LIMIT holds per source line and TOTAL_LIMIT for the whole program: loading
    more library lowers the first while the build gets slower.
    """
    if limit is None:
        return []
    found = []
    for item in evidence:
        key = item['key']
        most = limit if key.endswith(COMPILER_KEY) else total_limit if key.endswith(COMPILER_TOTAL_KEY) else None
        if most is None or not _number(item['base']) or not _number(item['candidate']):
            continue
        if item['candidate'] > item['base'] * (1 + (most + compiler_allowance(key, allowances)) / 100):
            found.append(item)
    return found


def uncounted_native(names, evidence):
    """Whether the programs suite ran without one native count to compare."""
    return 'programs' in names and not any(
        item['key'].endswith(' native executed total') and _number(item['base']) and _number(item['candidate'])
        for item in evidence)


def print_spread(tree, runs):
    """Run the compiler-throughput probe RUNS times on one tree; fixed inputs should differ by almost nothing."""
    samples = []
    for index in range(runs):
        work = CACHE / 'work' / 'spread'
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        samples.append(probe_compiler_throughput(tree, work)[1])
        print(f'run {index + 1}/{runs} done', flush=True)
    print(f"{'metric':<52} {'min':>12} {'max':>12} {'spread %':>9}")
    for key in samples[0]:
        values = [sample[key] for sample in samples if _number(sample.get(key))]
        if values and key.endswith(COMPILER_KEY):
            print(f'{key:<52} {min(values):>12.1f} {max(values):>12.1f} {(max(values) - min(values)) / min(values) * 100:>9.4f}')
    return 0


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def accepted_counts(base_commit, cand_tree):
    """({(suite, row): percent}, lines) a change accepts by adding lines "PERCENT% [SUITE ROW] reason" to COUNT_ACCEPTED.

    ROW is a gated key without " executed cost" or " executed total", so each
    line raises the limit of one row by PERCENT. Only lines the candidate adds
    to the base's file count, as for ACCEPTED, so a rise is argued once.
    """
    allowances, added = {}, []
    for line in _added_lines(base_commit, cand_tree, COUNT_ACCEPTED):
        percent, _, reason = line.partition('%')
        try:
            value = float(percent)
        except ValueError:
            value = 0.0
        found = ACCEPTED_SCOPE.match(reason.strip())
        words = found[1].split() if found else []
        if value <= 0 or len(words) < 2 or not reason.strip()[found.end():].strip():
            raise SystemExit(f'{COUNT_ACCEPTED}: expected "PERCENT% [SUITE ROW] reason" with a positive percent, got: {line!r}')
        if words[0] not in SUITES:
            raise SystemExit(f'{COUNT_ACCEPTED}: unknown suite {words[0]!r} ({", ".join(SUITES)}), got: {line!r}')
        row = (words[0], ' '.join(words[1:]))
        allowances[row] = allowances.get(row, 0.0) + value
        added.append(line)
    return allowances, added


def results_differ(evidence):
    """Compare the result metric of workloads present in the base revision."""
    # A workload name can itself contain "result", as in dyn-record-result.
    return any(not item['same'] for item in evidence
               if item['base'] is not None and item['key'].rpartition(' ')[2] == 'result')


def count_regressions(evidence, limit, allowances=None):
    """Executed counts do not depend on machine load, so they can gate a change.

    The gated metric is the executed cost (see BYTES_PER_INSTRUCTION and
    wasm_instruction_profile.OP_WEIGHTS), so moving bytes inline instead of
    through memory.copy/fill is not penalized and a division is not priced
    like an add. The raw total is reported beside it and gated only where an
    arm has no cost. Per-class counts (stores,
    locals, ...) are reported but not gated: a change may trade one class for
    another while the total falls. ALLOWANCES ({(suite, row): percent}, see
    accepted_counts) raise the limit of single rows.
    """
    if limit is None:
        return []
    costed = {(item['suite'], item['key'][:-len(' cost')]) for item in evidence
              if item['key'].endswith(' executed cost') and _number(item['base']) and _number(item['candidate'])}
    found = []
    for item in evidence:
        base, cand, key = item['base'], item['candidate'], item['key']
        if not _number(base) or not _number(cand):
            continue
        if key.endswith(' executed total'):
            if (item['suite'], key[:-len(' total')]) in costed:
                continue
        elif not key.endswith(' executed cost'):
            continue
        row = (item['suite'], key.removesuffix(COUNT_SUFFIXES[0]).removesuffix(COUNT_SUFFIXES[1]))
        allowed = limit + (allowances or {}).get(row, 0.0)
        if cand > base * (1 + allowed / 100) and cand - base > 0.5:
            found.append(item)
    return found


def render_markdown(report, regressions):
    lines = [f"Base `{report['base'][:12]}`, candidate `{str(report['candidate'])[:12]}`, "
             f"suites: {', '.join(report['suites'])}, {report['samples']} alternating pairs, "
             f"load {report['loadavg_before'][0]:.1f} -> {report['loadavg_after'][0]:.1f}.", '',
             '### Deterministic evidence (gates the check)', '',
             f'Gated: executed cost = executed instructions + op_weight + (copy_bytes + fill_bytes) / {BYTES_PER_INSTRUCTION}, '
             'where op_weight is the extra cost of divisions, square roots, indirect calls and memory.grow, '
             'or the raw total where an arm has no cost (native release runs: user-space instructions from perf_event_open).', '',
             '| suite | metric | base | candidate | |', '| --- | --- | ---: | ---: | --- |']
    flagged = {(item['suite'], item['key']) for item in regressions}
    for item in report['evidence']:
        mark = 'REGRESSED' if (item['suite'], item['key']) in flagged else ('same' if item['same'] else 'changed')
        lines.append(f"| {item['suite']} | {item['key']} | {_cell(item['base'])[:18]} | "
                     f"{_cell(item['candidate'])[:18]} | {mark} |")
    if report.get('compiler_accepted'):
        lines += ['', f'Compiler throughput rise accepted by this change ({ACCEPTED}):', ''] + [f'- {line}' for line in report['compiler_accepted']]
    if report.get('count_accepted'):
        lines += ['', f'Count rise accepted by this change ({COUNT_ACCEPTED}):', ''] + [f'- {line}' for line in report['count_accepted']]
    lines += ['', '### Paired timing (informational: hosted runners are noisy, trust only ratios far from 1)', '',
              '| suite | metric | base | candidate | cand/base | pairs |',
              '| --- | --- | ---: | ---: | ---: | ---: |']
    for row in report['rows']:
        ratio = f"{row['ratio']:.3f}" if row['ratio'] is not None else '-'
        lines.append(f"| {row['suite']} | {row['metric']} | {_cell(row['base'])} | {_cell(row['candidate'])} | "
                     f"{ratio} | {row['pairs']} |")
    return '\n'.join(lines) + '\n'


if __name__ == '__main__':
    raise SystemExit(main())
