"""Exercise pytest's root collection settings in an isolated repository tree."""
import os
from pathlib import Path
import shutil
import subprocess
import sys


def test_generated_outputs_are_ignored(tmp_path):
    root = Path(__file__).resolve().parents[1]
    shutil.copyfile(root / 'conftest.py', tmp_path / 'conftest.py')
    (tmp_path / 'tests').mkdir()
    (tmp_path / 'tests' / 'test_normal.py').write_text(
        'def test_normal():\n    assert True\n', encoding='utf-8')
    for directory in ('outputs', '.hidden'):
        (tmp_path / directory).mkdir()
        (tmp_path / directory / 'test_generated.py').write_text(
            'raise RuntimeError("generated artifact imported")\n', encoding='utf-8')

    run = subprocess.run(
        [sys.executable, '-m', 'pytest', '--collect-only', '-q', '--rootdir', str(tmp_path),
         '--confcutdir', str(tmp_path), '-p', 'no:cacheprovider'],
        cwd=tmp_path, env={**os.environ, 'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1'},
        capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stdout + run.stderr
    assert 'tests/test_normal.py::test_normal' in run.stdout.replace('\\', '/')
    assert '1 test collected' in run.stdout
