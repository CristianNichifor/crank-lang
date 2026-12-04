#!/usr/bin/env python3
"""Create a deterministic, commit-pinned experimental source package (no publish)."""
import argparse
import gzip
import hashlib
import json
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def git(*args):
    return subprocess.check_output(['git', *args], cwd=ROOT)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--revision', default='HEAD', help='Committed source revision')
    parser.add_argument('--output-dir', type=Path, default=ROOT/'outputs/release')
    args = parser.parse_args()
    commit = git('rev-parse', '--verify', args.revision+'^{commit}').decode().strip()
    name = 'unified-mvp-'+commit[:12]
    # git archive fixes entry metadata to the commit; gzip fixes timestamp and
    # embedded filename. Working files, build output and local secrets are absent.
    tar = git('archive', '--format=tar', '--prefix='+name+'/', commit)
    archive = gzip.compress(tar, compresslevel=9, mtime=0)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    path = args.output_dir/(name+'.tar.gz')
    path.write_bytes(archive)
    checksum = hashlib.sha256(archive).hexdigest()
    (args.output_dir/(name+'.sha256')).write_text(checksum+'  '+path.name+'\n')
    manifest = {'format': 'unified.experimental-source.v1', 'commit': commit,
                'archive': path.name, 'sha256': checksum, 'bytes': len(archive),
                'status': 'experimental work in progress',
                'build_and_smoke': 'python3 scripts/smoke_mvp.py',
                'reproducibility': 'Source archive for the same commit and Git/Python/zlib toolchain; not cross-toolchain binary reproducibility.'}
    (args.output_dir/(name+'.json')).write_text(json.dumps(manifest, indent=2)+'\n')
    print(path)
    print(checksum)


if __name__ == '__main__':
    main()
