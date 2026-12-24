#!/usr/bin/env python3
"""Run untimed CI correctness phases and preserve tool/source/status evidence."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys

if __package__:
    from .ci_stream import run as stream_process
else:
    from ci_stream import run as stream_process

ROOT=Path(__file__).resolve().parents[1]
OUTPUT=ROOT/'outputs/ci'
COMMANDS={
    'conformance':([sys.executable,'crank','verify','--output-dir','outputs/conformance'],2400),
    # The two conformance entry points are deliberately separate.  The
    # command-line implementations are supplied by conformance.py; keeping
    # the command here makes the phase boundary explicit to CI and local
    # callers alike.
    # CI uploads this fixed path from one checkout per phase job, so it does
    # not use the shard-private local default directories.
    'units':([sys.executable,'crank','verify','--phase','units','--output-dir','outputs/conformance'],2400),
    'corpus':([sys.executable,'crank','verify','--phase','corpus','--output-dir','outputs/conformance'],2400),
    'wasmtime':([sys.executable,'scripts/check_wasmtime.py','--output-dir',str(OUTPUT/'wasmtime')],1200),
}


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sources():
    tracked=subprocess.check_output(['git','ls-files','-z','--cached','--others','--exclude-standard'],cwd=ROOT).decode().split('\0')
    paths=[ROOT/name for name in tracked if name]
    return {str(p.relative_to(ROOT)):sha(p) for p in paths if p.is_file()}


def source_hash(snapshot):
    encoded=''.join(f'{name}\0{snapshot[name]}\n' for name in sorted(snapshot)).encode()
    return hashlib.sha256(encoded).hexdigest()


def run_context(phase_name, snapshot=None):
    machine=platform.machine()
    snapshot=sources() if snapshot is None else snapshot
    try:
        commit=capture(['git','rev-parse','HEAD'])
    except (OSError, RuntimeError, subprocess.CalledProcessError):
        commit=os.environ.get('GITHUB_SHA','unknown')
    return {'format':'unified.ci-receipt.v1',
            'commit':commit,
            'source_hash':source_hash(snapshot),
            'arch':os.environ.get('RUNNER_ARCH', {'x86_64':'x64','aarch64':'arm64'}.get(machine,machine)).lower(),
            'machine':machine,
            'run_id':os.environ.get('GITHUB_RUN_ID','local'),
            'attempt':os.environ.get('GITHUB_RUN_ATTEMPT','1'),
            'phase':phase_name}



def capture(command):
    result=subprocess.run(command,cwd=ROOT,capture_output=True,text=True,timeout=30)
    if result.returncode:
        raise RuntimeError(f'{command!r}: {result.stderr}')
    return result.stdout.strip()


def metadata():
    expected=os.environ.get('CI_EXPECTED_MACHINE')
    if expected and platform.machine()!=expected:
        raise RuntimeError(f'expected native {expected}, got {platform.machine()}')
    if sys.version_info[:3]!=(3,14,0): raise RuntimeError('CI requires Python 3.14.0')
    if capture(['node','--version'])!='v24.11.1': raise RuntimeError('CI requires Node 24.11.1')
    if importlib.metadata.version('wasmtime')!='51.0.0': raise RuntimeError('CI requires Wasmtime 51.0.0')
    tools={}
    for name,args in {'clang':['--version'],'wasm-ld':['--version'],'ld.lld':['--version'],'node':['--version'],
                      'rustc':['--version'],'go':['version'],'zig':['version']}.items():
        path=shutil.which(name)
        if path is None: raise RuntimeError(f'missing tool: {name}')
        tools[name]={'path':path,'resolved_path':str(Path(path).resolve()),
                     'sha256':sha(Path(path)),'version':capture([path,*args])}
    if tools['zig']['version']!='0.17.1': raise RuntimeError('CI requires Zig 0.17.1')
    if tools['go']['version'].split()[2]!='go1.27.4': raise RuntimeError('CI requires Go 1.27.4')
    if tools['rustc']['version'].split()[1]!='1.99.0': raise RuntimeError('CI requires Rust 1.99.0')
    if '22.' not in tools['clang']['version']: raise RuntimeError('CI requires Clang 22')
    if '22.' not in tools['ld.lld']['version']: raise RuntimeError('CI requires native LLD 22')
    if '--no-growable-memory' not in capture(['wasm-ld','--help']):
        raise RuntimeError('LLD lacks fixed-memory support')
    status=Path('/proc/self/status').read_text()
    tracer=next(line.split(':',1)[1].strip() for line in status.splitlines() if line.startswith('TracerPid:'))
    if tracer!='0': raise RuntimeError('LSan checks require an untraced process')
    report={'format':'unified.ci-environment.v1','commit':capture(['git','rev-parse','HEAD']),
            'git_status':capture(['git','status','--porcelain']),
            'machine':platform.machine(),'platform':platform.platform(),'python':sys.version,
            'unit_timeout_seconds':int(os.environ.get('UNI_UNIT_TEST_TIMEOUT_SECONDS','600')),
            'runner':{key:os.environ.get(key) for key in ('RUNNER_OS','RUNNER_ARCH','ImageOS','ImageVersion','GITHUB_RUN_ID','GITHUB_RUN_ATTEMPT','GITHUB_SHA')},
            'tools':tools,'pip':capture([sys.executable,'-m','pip','freeze','--all']),
            'packages':capture(['dpkg-query','-W','clang-22','lld-22','libclang-rt-22-dev','libc6']),
            'sources':sources()}
    (OUTPUT/'environment.json').write_text(json.dumps(report,indent=2)+'\n')


def promote_detail(name, evidence, report):
    if not isinstance(evidence, dict):
        raise ValueError('phase detail is not an object')
    if name in {'units', 'corpus', 'conformance'}:
        wanted = 'all' if name == 'conformance' else name
        if (evidence.get('format') != 'unified.conformance.v2'
                or evidence.get('phase') != wanted or evidence.get('complete') is not True):
            raise ValueError('incomplete or mismatched conformance detail receipt')
        if ('shard_index' in report or 'shard_count' in report) and (
                evidence.get('shard_index') != report.get('shard_index')
                or evidence.get('shard_count') != report.get('shard_count')):
            raise ValueError('conformance detail shard identity differs from phase request')
        results = evidence.get('results')
        if not isinstance(results, list) or not results or any(r.get('passed') is not True for r in results):
            raise ValueError('conformance result missing or failed')
        for field in ('planned_tasks','attempted_tasks','completed_tasks',
                      'planned_operations','attempted_operations','completed_operations',
                      'unit_inventory','direct_wasm'):
            if field in evidence:
                report[field] = evidence[field]
        report.update(producer_format=evidence['format'], producer_phase=wanted, producer_complete=True)
    elif name == 'wasmtime':
        if (evidence.get('format') != 'unified.wasmtime-check.v4'
                or evidence.get('post_hashes_verified') is not True
                or evidence.get('compiler_commit') != report['commit']
                or evidence.get('machine') != report['machine']
                or evidence.get('post_run_git', {}).get('head') != report['commit']):
            raise ValueError('incomplete or mismatched Wasmtime detail receipt')
        variants = evidence.get('variants')
        if not isinstance(variants, list) or not variants:
            raise ValueError('Wasmtime variants missing')
        tasks = []
        for variant in variants:
            source = variant.get('source')
            # Generated fixtures have destination-specific absolute paths.
            if variant.get('group') in {'fixed-region','trap'} or (
                    variant.get('group') == 'readonly' and Path(source).name == 'readonly-input.crk'):
                source = Path(source).name
            calls = variant.get('calls')
            if not isinstance(calls, list) or variant.get('checked_calls') != len(calls):
                raise ValueError('Wasmtime call inventory is incomplete')
            tasks.append({'group':variant.get('group'), 'backend':variant.get('backend'),
                          'source':source, 'calls':calls})
        report.update(planned_tasks=tasks, attempted_tasks=tasks, completed_tasks=tasks,
                      expected_groups=evidence.get('selected_groups'),
                      expected_calls=sum(len(t['calls']) for t in tasks),
                      completed_calls=sum(v['checked_calls'] for v in variants),
                      producer_format=evidence['format'], producer_phase='wasmtime', producer_complete=True)
    if name in {'units','corpus','wasmtime'}:
        if __package__:
            from .ci_aggregate import check_inventory
        else:
            from ci_aggregate import check_inventory
        check_inventory(name, report)


def phase(name, shard_index=None, shard_count=None):
    if (shard_index is None) != (shard_count is None):
        raise ValueError('shard index and count must be supplied together')
    if shard_index is not None and (name not in {'units','corpus'} or type(shard_index) is not int
                                    or type(shard_count) is not int or shard_count < 1
                                    or not 0 <= shard_index < shard_count):
        raise ValueError('invalid phase shard identity')
    command,timeout=COMMANDS[name]
    # Each shard writes its own detail directory, so one job can run several
    # shards at once; the unsharded phase keeps outputs/conformance.
    evidence=ROOT/'outputs/conformance'
    if shard_index is not None:
        evidence=evidence/f'{name}-shard-{shard_index}-of-{shard_count}'
        command = [*command[:-1], str(evidence.relative_to(ROOT)),
                   '--shard-index', str(shard_index), '--shard-count', str(shard_count)]
    before=sources()
    report=run_context(name, before)
    if shard_index is not None:
        report.update(shard_index=shard_index, shard_count=shard_count)
    report.update(command=command,timeout_seconds=timeout,sources=before,
                  planned_tasks=None,attempted_tasks=[],completed_tasks=[],
                  status='running',completed=False)
    detail = (evidence/'report.json' if name in {'units','corpus','conformance'}
              else OUTPUT/'wasmtime/report.json' if name == 'wasmtime' else None)
    # Wasmtime intentionally refuses to overwrite an existing report. Other
    # phases may be rerun locally, but cannot reuse an earlier detail report.
    if detail and name != 'wasmtime':
        detail.unlink(missing_ok=True)
    stem = f'{name}-shard-{shard_index}' if shard_index is not None else name
    print(f'[ci] starting {stem}; child stdout/stderr are streamed to console and outputs/ci/', flush=True)
    try:
        result=stream_process(command,cwd=ROOT,timeout=timeout,
            stdout_log=OUTPUT/f'{stem}.stdout.log',stderr_log=OUTPUT/f'{stem}.stderr.log',label=stem)
        report.update(returncode=result.returncode,phase_returncode=result.returncode,
                      child_returncode=result.child_returncode,timed_out=result.timed_out)
        if result.timed_out: report['error']='phase timeout; process group killed'
        if result.errors: report['stream_errors']=list(result.errors)
    except OSError as error:
        report.update(returncode=1,phase_returncode=1,child_returncode=None,error=str(error))
    report['post_hashes_verified']=before==sources()
    if not report['post_hashes_verified']: report['returncode']=1
    if detail and report['returncode'] == 0:
        try:
            promote_detail(name, json.loads(detail.read_text()), report)
        except (OSError, ValueError, TypeError, KeyError) as error:
            report['inventory_error']=f'phase detail report is invalid: {error}'
            report['returncode']=1
    report['status']='passed' if report.get('returncode') == 0 else 'failed'
    report['completed']=report['returncode'] == 0
    report['completion']='phase process exited and source snapshot was rechecked'
    (OUTPUT/f'{stem}.json').write_text(json.dumps(report,indent=2)+'\n')
    return report['returncode']


def phases(name, shard_indices, shard_count):
    """Run several shards of one phase, one per core at a time; each shard keeps about one core busy."""
    if not shard_indices:
        return phase(name, None, shard_count)
    if len(set(shard_indices)) != len(shard_indices):
        raise ValueError('shard indices must differ')
    with ThreadPoolExecutor(max_workers=min(len(shard_indices), os.cpu_count() or 1)) as pool:
        codes=list(pool.map(lambda index: phase(name, index, shard_count), shard_indices))
    return max(codes)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase',choices=['metadata',*COMMANDS])
    parser.add_argument('--shard-index',type=int,nargs='+',default=[],
                        help='One or more shards, run concurrently on the available cores')
    parser.add_argument('--shard-count',type=int)
    args=parser.parse_args()
    OUTPUT.mkdir(parents=True,exist_ok=True)
    if args.phase=='metadata': metadata(); return 0
    return phases(args.phase,args.shard_index,args.shard_count)


if __name__=='__main__':
    raise SystemExit(main())
