"""Diagnostic native config experiments; never replaces the conformance benchmark."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import random
import shutil
import statistics
import subprocess
import time

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.bench import benchmark_config as bench
from tests.test_config_program import summary, vectors

ROOT = Path(__file__).resolve().parents[2]
SEED = 2096128
MODES = ('baseline', 'no_duplicates', 'counters', 'phases')
PHASES = ('input', 'utf8', 'duplicates', 'fields', 'growth')


def sha(data):
    return hashlib.sha256(data).hexdigest()


def pins():
    result=bench.sources()
    for path in [*ROOT.glob('tools/profiling/profile_config*.py'),ROOT/'tests/test_config_profile.py']:
        if path.exists():
            result[str(path.relative_to(ROOT))]=sha(path.read_bytes())
    return result


def binaries(prepared):
    return {f'{backend}/{mode}':{'sha256':sha(Path(path).read_bytes()),'bytes':Path(path).stat().st_size}
            for backend,info in prepared.items() for mode,path in info['executables'].items()}


def generated_sources(prepared, dest):
    result={}
    for backend,info in prepared.items():
        for label,expected in info['sources'].items():
            path=dest/backend/label
            if not path.exists():
                path=ROOT/label
            actual=sha(path.read_bytes())
            if actual!=expected:
                raise AssertionError(f'Generated/source pin changed: {path}')
            result[f'{backend}/{label}']={'path':str(path),'sha256':actual}
    return result


def execute(path, wire, expected, backend, mode):
    start=time.perf_counter_ns()
    run=subprocess.run([path],input=wire,capture_output=True,timeout=60)
    elapsed=(time.perf_counter_ns()-start)/1e6
    if (run.returncode,run.stdout)!=expected:
        raise AssertionError(f'{backend}/{mode}: expected {expected!r}; got {(run.returncode,run.stdout)!r}, stderr {run.stderr[:1000]!r}')
    profile=None
    if mode in ('counters','phases'):
        profile=json.loads(run.stderr)
        if profile.get('mode')!=mode or profile.get('backend')!=backend:
            raise AssertionError(f'Bad profile identity: {profile}')
        if mode=='phases':
            if profile.get('counters') or set(profile.get('phase_ns',{}))!=set(PHASES):
                raise AssertionError('Phase binary must have exactly the declared phases and no counters')
            if any(not isinstance(n,int) or n<0 for n in profile['phase_ns'].values()):
                raise AssertionError('Invalid phase clock delta')
        elif profile.get('phase_ns'):
            raise AssertionError('Counter binary must not collect phase times')
    elif run.stderr:
        raise AssertionError(f'Unexpected stderr: {run.stderr!r}')
    return {'process_ms':elapsed,'profile':profile}


def verify(prepared):
    cases=dict(vectors())
    data=bench.workloads()
    for wire,expected in data.values():
        cases[wire]=expected
    counts={}
    counters={}
    for backend,info in prepared.items():
        paths=info['executables']
        if set(paths)!=set(MODES):
            raise AssertionError('Exactly four diagnostic variants required')
        for mode in ('baseline','counters','phases'):
            for wire,expected in cases.items():
                execute(paths[mode],wire,expected,backend,mode)
            counts[f'{backend}/{mode}']=len(cases)
        for wire,expected in data.values():
            execute(paths['no_duplicates'],wire,expected,backend,'no_duplicates')
        # This is intentionally NOT equivalent on duplicate inputs. Assert that
        # distinction explicitly instead of pretending the altered parser passes.
        duplicate=b'a="1"\na="2"\n'
        changed=summary([(b'',b'a',b'1'),(b'',b'a',b'2')])
        execute(paths['no_duplicates'],duplicate,changed,backend,'no_duplicates')
        counts[f'{backend}/no_duplicates']=len(data)+1
        counters[backend]={}
        for label,(wire,expected) in data.items():
            record=execute(paths['counters'],wire,expected,backend,'counters')['profile']['counters']
            n={'small':32,'medium':256,'large':2048}[label]
            if record['prior_entry_visits']!=n*(n-1)//2 or record['key_comparisons']!=(n//32)*(32*31//2):
                raise AssertionError(f'Unexpected duplicate visits/key checks: {record}')
            counters[backend][label]=record
    return {'case_counts':counts,'counters':counters,'counter_captures':6,'duplicate_disabled_is_non_equivalent':True}


def describe(xs):
    return {'median':statistics.median(xs),'min':min(xs),'max':max(xs)}


def render(report):
    def cell(xs):
        s=describe(xs)
        return f'{s["median"]:.3f} [{s["min"]:.3f}–{s["max"]:.3f}]'
    rows=report['samples']
    out=['# Native configuration diagnostic profile','',
         'This experiment changes diagnostic copies only. Disabling duplicate detection is not a valid parser optimization: duplicate inputs intentionally change behavior. No compiler, library or benchmark port was changed.','',
         f'Measured source revision: `{report["git_commit"]}`. {report["rounds"]} randomized paired rounds on the same unique 2,048-entry input.','',
         '| Backend | Baseline process ms | Duplicate-disabled process ms | Paired removal difference ms |',
         '| --- | ---: | ---: | ---: |']
    for backend in report['prepared']:
        base={r['round']:r['metrics']['process_ms'] for r in rows if r['backend']==backend and r['mode']=='baseline'}
        skip={r['round']:r['metrics']['process_ms'] for r in rows if r['backend']==backend and r['mode']=='no_duplicates'}
        out.append(f'| {backend} | {cell(list(base.values()))} | {cell(list(skip.values()))} | {cell([base[i]-skip[i] for i in base])} |')
    out += ['','The removal difference includes resulting compiler/code-layout changes and scheduling noise; it is not an exact attribution of the previous benchmark gap. These are native process-wall times, including startup and IO.','',
            '| Instrumented backend | Input ms | UTF-8 ms | Duplicate scan ms | Field construction ms | Table growth ms |',
            '| --- | ---: | ---: | ---: | ---: | ---: |']
    for backend in report['prepared']:
        phases=[r['metrics']['profile']['phase_ns'] for r in rows if r['backend']==backend and r['mode']=='phases']
        out.append(f'| {backend} | '+' | '.join(cell([p[k]/1e6 for p in phases]) for k in PHASES)+' |')
    out += ['','Phase builds have coarse clock instrumentation, not per-iteration counters. Scopes are inclusive of callees; see each generator’s notes for exact boundaries. They do not cover every parse/summary/cleanup operation. Instrumentation can alter optimization; do not subtract these numbers from uninstrumented process times.','',
            '## Counter-only observations','',
            'Counters are from separately compiled instrumented copies, not the timed baseline or phase binaries. Requested memcpy sizes do not prove physical memory traffic. Realloc-internal copies and compiler-generated moves are not counted.','']
    for backend,data in report['verification']['counters'].items():
        out += [f'### {backend}, large input','','| Counter | Count / requested bytes |','| --- | ---: |']
        for key,value in data['large'].items():
            out.append(f'| {key} | {value} |')
        out.append('')
    out += ['## Limits','',
            '- No perf sample was collected: perf is not installed. No packages or kernel settings were changed.',
            '- Project-only quiet window, warm unmanaged caches, no machine-wide isolation. Ranges are observed min–max, not confidence intervals.',
            '- The same generated input/oracle is used throughout; full-semantic variants also pass the original parser corpus. The skipped variant is checked only on known-unique inputs plus an explicit altered-semantics witness.',
            '- Neither similar Zig/Unified timings nor this experiment proves bounds-check overhead. Native generated equality is a scalar byte loop without per-byte bounds traps; the reference uses memcmp.',
            '- This native experiment does not establish why direct Wasm beat Clang Wasm. Both Wasm backends use custom first-fit allocation; Clang Wasm does not call libc malloc/realloc here.',
            '', 'Generator notes:', '']
    for backend,info in report['prepared'].items():
        for note in info.get('notes',[]):
            out.append(f'- {backend}: {note}')
    return '\n'.join(out)+'\n'


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase',choices=['verify','measure'])
    parser.add_argument('--output-dir',type=Path,default=ROOT/'outputs/config-profile')
    parser.add_argument('--samples',type=int,default=9)
    args=parser.parse_args()
    if args.samples<3:
        parser.error('At least three paired rounds required')
    dest=args.output_dir.resolve()
    dest.mkdir(parents=True,exist_ok=True)
    tools={'clang':shutil.which('clang')}
    if not tools['clang']:
        parser.error('clang required')
    from tools.profiling import profile_config_native
    from tools.profiling import profile_config_reference
    before=pins()
    prepared={'unified':profile_config_native.prepare(dest/'unified',tools),
              'c':profile_config_reference.prepare(dest/'c',tools)}
    inventory=binaries(prepared)
    generated=generated_sources(prepared,dest)
    verification=verify(prepared)
    wire,expected=bench.workloads()['large']
    report={'format':'unified.config-profile.v1','git_commit':bench.command(['git','rev-parse','HEAD']).stdout.decode().strip(),
            'git_status':bench.command(['git','status','--porcelain']).stdout.decode(),
            'started_utc':datetime.now(timezone.utc).isoformat(),'rounds':args.samples,'seed':SEED,
            'source_hashes':before,'artifacts':inventory,'generated_source_hashes':generated,
            'prepared':prepared,'verification':verification,
            'clang_version':bench.command([tools['clang'],'--version']).stdout.decode(),
            'input':{'bytes':len(wire),'sha256':sha(wire),'expected_status':expected[0],'expected_stdout':expected[1].decode()},
            'perf_available':shutil.which('perf') is not None}
    if args.phase=='measure':
        rng=random.Random(SEED)
        report['samples']=[]
        for i in range(args.samples):
            jobs=[(backend,mode) for backend in prepared for mode in ('baseline','no_duplicates','phases')]
            rng.shuffle(jobs)
            for backend,mode in jobs:
                metrics=execute(prepared[backend]['executables'][mode],wire,expected,backend,mode)
                report['samples'].append({'round':i,'backend':backend,'mode':mode,'metrics':metrics})
            print(f'Round {i+1}/{args.samples} passed',flush=True)
    if before!=pins() or inventory!=binaries(prepared) or generated!=generated_sources(prepared,dest):
        raise AssertionError('Profile inputs/artifacts changed')
    report['post_hashes_verified']=True
    (dest/('raw.json' if args.phase=='measure' else 'verification.json')).write_text(json.dumps(report,indent=2)+'\n')
    if args.phase=='measure':
        (dest/'report.md').write_text(render(report))
    print(f'{args.phase}: {sum(verification["case_counts"].values())} comparisons plus {verification["counter_captures"]} counter captures passed')


if __name__=='__main__':
    main()
