"""Reproduce the two-package shipping example outside a checkout."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / 'applications' / 'package_client'


@unittest.skipUnless((ROOT / '.git').exists(), 'installer uses the current commit')
class PackageClientTests(unittest.TestCase):
    def test_local_rebuild_and_review(self):
        env = os.environ.copy()
        env.pop('PYTHONPATH', None)
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp).resolve()
            tool = workspace / 'toolchain'
            subprocess.run([sys.executable, ROOT / 'scripts/install.py', tool],
                           cwd=workspace, env=env, check=True, timeout=120)

            def cli(folder, *args, error=None):
                result = subprocess.run([sys.executable, tool / 'crank', *args], cwd=folder,
                                        env=env, text=True, capture_output=True, timeout=120)
                message = (args, result.stdout, result.stderr)
                if error:
                    self.assertNotEqual(result.returncode, 0, message)
                    self.assertIn(error, result.stderr + result.stdout, message)
                    self.assertNotIn('Traceback', result.stderr, message)
                else:
                    self.assertEqual(result.returncode, 0, message)
                return result.stdout.strip()

            cli(workspace, 'new', 'quote')
            app = workspace / 'quote'
            shutil.copyfile(SAMPLE / 'main.crk', app / 'main.crk')
            shutil.copytree(SAMPLE / 'rates', workspace / 'rates')
            args = ('add', 'rates', '--path', '../rates')
            cli(app, *args)
            cli(app, 'lock', '--check')
            lock = app / 'crank.lock'
            pinned = lock.read_bytes()
            policy = (app / 'crank.toml').read_bytes()

            # A fresh workspace needs only the two packages at the same relative paths.
            copy = workspace / 'offline'
            shutil.copytree(app, copy / 'quote')
            shutil.copytree(workspace / 'rates', copy / 'rates')
            app = copy / 'quote'
            lock = app / 'crank.lock'
            cli(app, 'lock', '--check')
            self.assertEqual(cli(app, 'run'), '625')
            cli(app, 'build', '--target', 'native', '--native-artifact', 'exe', '-o', 'bin')
            exe = app / 'bin' / ('program.exe' if os.name == 'nt' else 'program')
            self.assertEqual(subprocess.check_output([exe], cwd=app, timeout=30).strip(), b'625')

            shipping = copy / 'rates' / 'shipping.crk'
            revised = shipping.read_text().replace('* 125', '* 150')
            shipping.write_text(revised)
            cli(app, 'run', error='E802')
            cli(app, *args, error='--update')
            self.assertEqual(lock.read_bytes(), pinned)
            cli(app, *args, '--update')
            self.assertNotEqual(lock.read_bytes(), pinned)
            self.assertEqual(cli(app, 'run'), '650')

            # Accepting source changes does not grant the library output.
            shipping.write_text(revised.replace('mut grams:', 'print(777)\n    mut grams:'))
            cli(app, *args, '--update')
            self.assertEqual((app / 'crank.toml').read_bytes(), policy)
            cli(app, 'check', error='rates uses output')
            self.assertNotIn('777', cli(app, 'run', error='E410'))
