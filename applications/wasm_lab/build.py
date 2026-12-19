"""Bundle both freestanding kernels and the playground in one offline page."""
import argparse
import base64
from pathlib import Path
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def build(destination):
    page = (HERE / 'index.html').read_text(encoding='utf-8')
    with tempfile.TemporaryDirectory() as temp:
        for backend in ('direct', 'clang'):
            output = Path(temp) / backend
            subprocess.run([sys.executable, ROOT / 'crank', 'build', HERE / 'julia.crk',
                            '--profile', 'freestanding', '--target', 'wasm', '--release',
                            '--wasm-backend', backend, '-o', output], cwd=ROOT, check=True)
            data = (output / 'module.wasm').read_bytes()
            page = page.replace(f'@{backend}@', base64.b64encode(data).decode('ascii'))
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(page, encoding='utf-8')
    print(destination.resolve())


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('-o', type=Path, default=ROOT / 'outputs/wasm-lab/index.html')
    build(parser.parse_args().o)
