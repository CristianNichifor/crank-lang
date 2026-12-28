"""Reproduce the two-package shipping example outside a checkout."""
from contextlib import contextmanager
import json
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
    @contextmanager
    def installed_client(self, *, prefix=None):
        env = os.environ.copy()
        env.pop('PYTHONPATH', None)
        with tempfile.TemporaryDirectory(prefix=prefix) as tmp:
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
            yield workspace, app, cli

    def assert_native_quote(self, app, cli, expected):
        cli(app, 'build', '--target', 'native', '--native-artifact', 'exe', '-o', 'bin')
        exe = app / 'bin' / ('program.exe' if os.name == 'nt' else 'program')
        self.assertEqual(subprocess.check_output([exe], cwd=app, timeout=30).strip(), expected)

    def test_registry_update_survives_relocation_without_the_registry(self):
        with self.installed_client() as (workspace, app, cli):
            package = workspace / 'rates'
            (package / 'crank.toml').write_text('[package]\nname = "rates"\n')
            registry = workspace / 'registry'
            publish = ('publish', '--registry', registry, '--license', 'MIT', '--version')
            install = ('add', 'rates', '--registry', registry, '--version', '^1.0.0')
            cli(package, *publish, '1.0.0')
            cli(app, *install)
            self.assertEqual(cli(app, 'run'), '625')
            lock = app / 'crank.lock'
            original = lock.read_bytes()
            source = package / 'shipping.crk'
            for version, price in (('1.1.0', '150'), ('2.0.0', '200')):
                source.write_text((SAMPLE / 'rates/shipping.crk').read_text().replace('* 125', '* ' + price))
                cli(package, *publish, version)
            cli(app, *install)
            self.assertEqual(lock.read_bytes(), original)
            cli(app, *install, '--update')
            self.assertIn('registry+1.1.0#MIT', lock.read_text())
            offline = workspace / 'offline'
            app.rename(offline)
            shutil.rmtree(package)
            shutil.rmtree(registry)
            cli(offline, 'lock', '--check')
            check = ('lock', '--check', '--json')
            pin = (offline / 'crank.lock').read_bytes()
            cached = offline / '.crank-registry/rates/shipping.crk'
            data = cached.read_bytes()
            cached.write_bytes(data + b'\n')
            stale = json.loads(cli(offline, *check, error='stale'))
            tree, change = stale['changes']
            self.assertEqual((tree['kind'], change['kind'], change['root'], change['path']),
                             ('tree', 'source', 'rates', 'shipping.crk'))
            self.assertIn('restore pinned sources', stale['diagnostics'][-1])
            self.assertEqual((offline / 'crank.lock').read_bytes(), pin)
            cached.write_bytes(data)
            self.assertEqual(json.loads(cli(offline, *check))['status'], 'current')
            report = json.loads(cli(offline, 'effects', 'main.crk'))
            self.assertEqual(report['libraries'], {'project': {'output': ['main', 'print']}, 'rates': {}})
            self.assertEqual(report['refused'], {'project': {}, 'rates': {}})
            self.assertEqual(cli(offline, 'run'), '650')
            self.assert_native_quote(offline, cli, b'650')
            self.assertFalse(registry.exists())

    def test_installed_check_tracks_import_repair_with_a_locked_package(self):
        with self.installed_client(prefix='package client ') as (workspace, app, cli):
            cli(app, 'add', 'rates', '--path', '../rates')
            receipts = {app / name: (app / name).read_bytes() for name in ('crank.toml', 'crank.lock')}
            env = os.environ.copy()
            env.pop('PYTHONPATH', None)

            def check(tool, cache, status):
                result = subprocess.run(
                    [sys.executable, tool / 'crank', 'check', 'main.crk', '--json', '--cache', cache],
                    cwd=app, env=env, text=True, capture_output=True, timeout=120)
                self.assertEqual(result.returncode, status, (tool, result.stdout, result.stderr))
                self.assertEqual(result.stderr, '')
                report = json.loads(result.stdout)
                self.assertEqual(report['ok'], status == 0)
                for path, data in receipts.items():
                    self.assertEqual(path.read_bytes(), data, path)
                # Cached checks omit the whole-program function list.
                return {k: v for k, v in report.items() if k not in ('milliseconds', 'functions')}

            def compare(status=0):
                fresh = check(ROOT, 'off', status)
                installed = check(workspace / 'toolchain', 'on', status)
                self.assertEqual(installed, fresh)
                return installed

            (app / 'main.crk').write_text('import cost.{quote}\nfn main() { print(quote()) }\n')
            cost = app / 'cost.crk'
            header = 'import "rates:shipping"\n'
            body = ('pub fn quote() -> u64 {\n'
                    '    let order = [1]u32 { 1000 }\n'
                    '    return shipping.cents(order)\n'
                    '}\n')
            cost.write_text(header + body)
            compare()
            self.assertEqual(cli(app, 'run'), '500')
            self.assert_native_quote(app, cli, b'500')
            body = body.replace('1000', '1001')
            cost.write_text(header + body)
            compare()
            self.assertEqual(cli(app, 'run'), '625')
            self.assert_native_quote(app, cli, b'625')

            cost.write_text(header + 'import extra.{fee}\n' + body.replace('cents(order)', 'cents(order) + fee()'))
            failed = compare(1)
            issue, = failed['issues']
            self.assertEqual((issue['code'], issue['line'], issue['column']), ('E202', 2, 1))
            self.assertEqual((issue['start'], issue['end']), (len(header), len(header) + len('import')))
            diagnostic, = failed['diagnostics']
            self.assertIn(f'{cost}:2:1: error[E202]', diagnostic)
            self.assertIn('extra.crk', diagnostic)

            # A broken import must leave the previous successful native
            # publication usable while the user repairs the dependency.
            exe = app / 'bin' / ('program.exe' if os.name == 'nt' else 'program')
            previous = exe.read_bytes()
            cli(app, 'build', '--target', 'native', '--native-artifact', 'exe', '-o', 'bin', error='E202')
            self.assertEqual(exe.read_bytes(), previous)
            self.assertEqual(subprocess.check_output([exe], cwd=app, env=env, timeout=30).strip(), b'625')

            (app / 'extra.crk').write_text('pub fn fee() -> u64 { return 5 }\n')
            repaired = compare()
            self.assertEqual((repaired['diagnostics'], repaired['issues']), ([], []))
            self.assertEqual(cli(app, 'run'), '630')
            self.assert_native_quote(app, cli, b'630')
            cli(app, 'lock', '--check')
            for path, data in receipts.items():
                self.assertEqual(path.read_bytes(), data, path)

    def test_local_rebuild_and_review(self):
        with self.installed_client() as (workspace, app, cli):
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
            self.assert_native_quote(app, cli, b'625')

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
