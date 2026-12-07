#!/usr/bin/env python3
"""Run untimed CI correctness phases and preserve tool/source/status evidence."""
import argparse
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
    'conformance':([sys.executable,'uni.py','verify'],2400),
    'wasmtime':([sys.executable,'scripts/check_wasmtime.py','--output-dir',str(OUTPUT/'wasmtime')],1200),
}


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sources():
    tracked=subprocess.check_output(['git','ls-files','-z','--cached','--others','--exclude-standard'],cwd=ROOT).decode().split('\0')
    paths=[ROOT/name for name in tracked if name]
    return {str(p.relative_to(ROOT)):sha(p) for p in paths if p.is_file()}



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


def phase(name):
    command,timeout=COMMANDS[name]
    before=sources()
    report={'command':command,'timeout_seconds':timeout,'sources':before}
    print(f'[ci] starting {name}; child stdout/stderr are streamed to console and outputs/ci/', flush=True)
    try:
        result=stream_process(command,cwd=ROOT,timeout=timeout,
            stdout_log=OUTPUT/f'{name}.stdout.log',stderr_log=OUTPUT/f'{name}.stderr.log',label=name)
        report.update(returncode=result.returncode,phase_returncode=result.returncode,
                      child_returncode=result.child_returncode,timed_out=result.timed_out)
        if result.timed_out: report['error']='phase timeout; process group killed'
        if result.errors: report['stream_errors']=list(result.errors)
    except OSError as error:
        report.update(returncode=1,phase_returncode=1,child_returncode=None,error=str(error))
    report['post_hashes_verified']=before==sources()
    if not report['post_hashes_verified']: report['returncode']=1
    (OUTPUT/f'{name}.json').write_text(json.dumps(report,indent=2)+'\n')
    return report['returncode']


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase',choices=['metadata',*COMMANDS])
    args=parser.parse_args()
    OUTPUT.mkdir(parents=True,exist_ok=True)
    if args.phase=='metadata': metadata(); return 0
    return phase(args.phase)


if __name__=='__main__':
    raise SystemExit(main())
