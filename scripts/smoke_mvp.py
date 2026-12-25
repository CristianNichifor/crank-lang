#!/usr/bin/env python3
"""Build and check the experimental config application from any working directory."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def run(args, data=None):
    return subprocess.run(args, cwd=ROOT, input=data, capture_output=True, timeout=180)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', type=Path, default=ROOT/'outputs/mvp-smoke')
    args = parser.parse_args()
    dest = args.output_dir.resolve()
    for tool in ('clang','node'):
        if shutil.which(tool) is None:
            parser.error(f'{tool} must be on PATH')
    uni = [sys.executable,str(ROOT/'crank'),'build',str(ROOT/'examples/config-arena-report.crk')]
    variants = {
        'native': ['--target','native','--release','--native-artifact','exe'],
        'direct': ['--target','wasm','--wasm-backend','direct'],
        'clang': ['--target','wasm','--release'],
    }
    cases = [('sample.cfg',0,b'entries 5 section-bytes 20 key-bytes 27 value-bytes 34 digest 59794\n'),
             ('malformed.cfg',1,b'error duplicate-key bytes 41 45\n')]
    evidence = {'format':'unified.mvp-smoke.v1','artifacts':{}}
    for key,flags in variants.items():
        directory = dest/key
        build = run([*uni,*flags,'-o',str(directory)])
        if build.returncode:
            raise RuntimeError(build.stderr.decode(errors='replace')+build.stdout.decode(errors='replace'))
        program = directory/('program' if key=='native' else 'module.wasm')
        command = [str(program)] if key=='native' else ['node',str(ROOT/'runtime/js/wasm-call.mjs'),str(directory)]
        for filename,status,expected in cases:
            result=run(command,(ROOT/'examples/config'/filename).read_bytes())
            if (result.returncode,result.stdout)!=(status,expected):
                raise AssertionError(f'{key}/{filename}: {result.returncode}, {result.stdout!r}, {result.stderr!r}')
        evidence['artifacts'][key]={'sha256':hashlib.sha256(program.read_bytes()).hexdigest(),
                                    'bytes':program.stat().st_size,'checked_cases':len(cases)}
        print(key+': sample and error passed')
    # Exercise the lazy tools.checks import in the unpacked source tree.
    fuzz = run([sys.executable, str(ROOT / 'crank'), 'fuzz', '--seed', '0', '--json'])
    if fuzz.returncode:
        raise RuntimeError(fuzz.stderr.decode(errors='replace') + fuzz.stdout.decode(errors='replace'))
    report = json.loads(fuzz.stdout)
    if not report['ok'] or [(e['seed'], e['outcome']) for e in report['entries']] != [(0, 'agreed')]:
        raise AssertionError(f'packaged fuzz failed: {report!r}')
    evidence['fuzz'] = report
    print('fuzz: seed 0 agreed')
    (dest/'smoke.json').write_text(json.dumps(evidence,indent=2)+'\n')


if __name__=='__main__':
    main()
