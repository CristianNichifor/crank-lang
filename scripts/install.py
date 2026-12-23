#!/usr/bin/env python3
"""Install the current committed Crank toolchain into a new local directory."""
import argparse
import io
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]
INPUTS = ('crank', 'crank-stream', 'crank.py', 'crank_lang', 'base', 'core',
          'runtime', 'tools', 'examples', 'LICENSE', 'LICENSE-APACHE', 'LICENSE-MIT',
          'LICENSE-UNICODE')
# The registry that `crank --explain` reads and every page its answers name.
# tests/test_local_install.py compares this list with the catalogue.
DOCS = ('docs/design/design-order.md', 'docs/reference/agent-quick-reference.md',
        'docs/reference/borrowed-dispatch.md', 'docs/reference/c-interop.md',
        'docs/reference/checked-docs.md', 'docs/reference/iteration.md',
        'docs/reference/resource-profiles.md', 'docs/reference/stored-views.md',
        'docs/reference/wasm-workers.md')


def git(*args):
    return subprocess.check_output(['git', *args], cwd=ROOT,
                                   env=dict(os.environ, GIT_NO_LAZY_FETCH='1'))


def expected(name, entry):
    if name.parts[0] in INPUTS:
        return True
    path = name.as_posix()
    if entry.isdir():
        return any(page.startswith(path + '/') for page in DOCS)
    return path in DOCS


def unpack(data, folder):
    with tarfile.open(fileobj=io.BytesIO(data), mode='r:') as archive:
        for entry in archive:
            name = Path(entry.name)
            if (not name.parts or name.anchor or '..' in name.parts or
                    '\\' in entry.name or ':' in entry.name or not expected(name, entry)):
                raise ValueError(f'unexpected installation path {entry.name!r}')
            target = folder / name
            if entry.isdir():
                target.mkdir()
            elif entry.isfile():
                with archive.extractfile(entry) as source, target.open('xb') as output:
                    shutil.copyfileobj(source, output)
                if entry.mode & 0o111:
                    target.chmod(0o755)
            else:
                raise ValueError(f'unsupported installation entry {entry.name!r}')


def install(destination):
    parent = destination.parent.resolve(strict=True)
    target = parent / destination.name
    if not destination.name or destination.name == '..' or os.path.lexists(target):
        raise ValueError(f'destination already exists or is invalid: {destination}')
    if ROOT == parent or ROOT in parent.parents:
        raise ValueError('choose a destination outside the source checkout')
    if not (ROOT / '.git').exists():
        raise ValueError('run the installer from a Git checkout')
    commit = git('rev-parse', '--verify', 'HEAD^{commit}').decode().strip()
    # Keep Git from rewriting installed bytes according to the host checkout policy.
    # A page missing from the commit stops the archive, so no installation names an absent file.
    data = git('-c', 'core.autocrlf=false', 'archive', '--format=tar', commit, '--', *INPUTS, *DOCS)
    with tempfile.TemporaryDirectory(dir=parent) as temp:
        stage = Path(temp) / 'toolchain'
        stage.mkdir(mode=0o700)
        unpack(data, stage)
        (stage / 'REVISION').write_text(commit + '\n', encoding='ascii')
        if os.path.lexists(target):
            raise FileExistsError(target)
        stage.rename(target)
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('destination', type=Path, help='New directory under an existing parent')
    args = parser.parse_args()
    try:
        target = install(args.destination)
    except (OSError, ValueError, tarfile.TarError, subprocess.CalledProcessError) as exc:
        parser.error(str(exc))
    print(target / 'crank')


if __name__ == '__main__':
    main()
