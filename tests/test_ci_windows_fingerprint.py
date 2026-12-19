"""Offline Windows fingerprint checks with mocked runner processes."""
import json
from contextlib import redirect_stderr
import io
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts import ci_windows_fingerprint as fingerprint
from scripts import ci_windows_reuse as reuse


class WindowsFingerprintTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.commit = 'a' * 40
        self.inventory = b'100644 blob ' + b'b' * 40 + b'\ttracked.txt\0'
        self.file = self.root / 'tracked.txt'
        self.file.write_bytes(b'hello\r\n')
        self.executables = {}
        for command, _ in fingerprint.COMMANDS.values():
            path = self.root / (command + '.exe')
            path.write_bytes(command.encode('ascii'))
            self.executables[command] = path
        self.environ = dict(fingerprint.FIXED_ENVIRONMENT, RUNNER_OS='Windows', RUNNER_ARCH='X64',
                            ImageOS='win25', ImageVersion='20261218.1.0', GITHUB_SHA=self.commit,
                            GITHUB_RUN_ID='21', GITHUB_RUN_ATTEMPT='1', PLATFORM_UNIT_SHARD='0/4',
                            PATH='synthetic path', GITHUB_TOKEN='sensitive-token',
                            SECRET_CUSTOM='sensitive-custom')
        self.environ.update(WindowsSdkDir=str(self.root), SystemRoot=str(self.root))
        for folder in ('Include', 'Lib', 'System32'):
            (self.root / folder).mkdir()
        for filename in ('Include/windows.h', 'Lib/kernel32.lib', 'clang.dll', 'module.py',
                         'System32/kernel32.dll', 'System32/ntdll.dll', 'System32/ucrtbase.dll'):
            (self.root / filename).write_bytes(b'original')
        self.job = 'units 0/4 (windows-latest)'
        self.status = b''
        self.version = b'example tool version (sensitive-output)'

    def probe(self, command, root, environ):
        if command[1] == 'rev-parse':
            return self.commit.encode('ascii') + b'\n'
        if command[1] == 'status':
            return self.status
        if command[1] == 'ls-tree':
            return self.inventory
        if command[1] == '--version':
            return self.version
        self.fail(f'unexpected mocked command {command[1]}')

    def collect(self):
        with (patch.object(fingerprint.sys, 'platform', 'win32'),
              patch.object(fingerprint.sys, 'executable', str(self.executables['python'])),
              patch.object(fingerprint.platform, 'version', return_value='10.0.26100'),
              patch.object(fingerprint.os, 'cpu_count', return_value=4),
              patch.object(fingerprint, 'resolve_executable', side_effect=lambda name, env: self.executables[name]),
              patch.object(fingerprint, 'probe', side_effect=self.probe),
              patch.object(fingerprint.importlib.metadata, 'distributions', return_value=[
                  self.package('pytest', '9.2.0')])):
            return fingerprint.collect(self.root, self.job, self.environ)

    def test_receipt_identity_and_no_raw_secret_values(self):
        receipt = self.collect()
        self.assertEqual((receipt['run_id'], receipt['attempt'], receipt['commit'], receipt['job']),
                         (21, 1, self.commit, self.job))
        reuse.check_tools(receipt['tools'])
        serialized = json.dumps(receipt)
        for value in ('sensitive-token', 'sensitive-custom', 'sensitive-output', 'synthetic path'):
            self.assertNotIn(value, serialized)
        self.assertEqual(receipt, self.collect())
        self.environ['SECRET_CUSTOM'] = 'another-secret'
        self.assertEqual(receipt, self.collect())

    def test_subprocess_environment_is_allowlisted(self):
        with patch.object(fingerprint.subprocess, 'check_output', return_value=b'data') as command:
            self.assertEqual(fingerprint.probe(['tool', '--version'], self.root, self.environ), b'data')
        child = command.call_args.kwargs['env']
        self.assertEqual(child['GIT_OPTIONAL_LOCKS'], '0')
        self.assertEqual(child['PATH'], 'synthetic path')
        self.assertNotIn('GITHUB_TOKEN', child)
        self.assertNotIn('SECRET_CUSTOM', child)
        self.assertNotIn('GITHUB_SHA', child)
        self.assertEqual(command.call_args.kwargs['stderr'], subprocess.DEVNULL)

    def test_actual_checkout_bytes_and_tool_versions_are_fingerprinted(self):
        original = self.collect()['tools']
        self.file.write_bytes(b'hello\n')
        changed_checkout = self.collect()['tools']
        self.assertNotEqual(original['checkout_digest'], changed_checkout['checkout_digest'])
        self.version = b'new version'
        new_version = self.collect()['tools']
        self.assertNotEqual(changed_checkout['clang'], new_version['clang'])
        self.executables['clang'].write_bytes(b'new binary')
        self.assertNotEqual(new_version['clang'], self.collect()['tools']['clang'])

    def test_allowed_environment_change_invalidates_fingerprint(self):
        before = self.collect()['tools']['environment_digest']
        self.environ['CPATH'] = 'local include directory'
        self.assertNotEqual(before, self.collect()['tools']['environment_digest'])

    def test_missing_setting_and_wrong_job_fail_closed(self):
        self.environ.pop('PYTHONUTF8')
        with self.assertRaisesRegex(ValueError, 'unexpected test setting'):
            self.collect()
        self.environ['PYTHONUTF8'] = '1'
        self.environ['PLATFORM_UNIT_SHARD'] = '1/4'
        with self.assertRaisesRegex(ValueError, 'shard environment differs'):
            self.collect()

    def test_dirty_and_wrong_commit_fail_closed(self):
        self.status = b' M tracked.txt\n'
        with self.assertRaisesRegex(ValueError, 'checkout is dirty'):
            self.collect()
        self.status = b''
        self.environ['GITHUB_SHA'] = 'c' * 40
        with self.assertRaisesRegex(ValueError, 'checked-out commit differs'):
            self.collect()

    def test_unsupported_tracked_file_and_path_escape_fail_closed(self):
        for mode, name, reason in [('120000', 'tracked.txt', 'unsupported tracked file kind'),
                                   ('100644', '../elsewhere', 'invalid tracked file path'),
                                   ('100644', 'C:/elsewhere', 'invalid tracked file path')]:
            with self.subTest(name=name, mode=mode):
                self.inventory = f'{mode} blob {"b" * 40}\t{name}\0'.encode('ascii')
                with self.assertRaisesRegex(ValueError, reason):
                    self.collect()

    def test_missing_tool_and_version_fail_closed(self):
        with patch.object(fingerprint.shutil, 'which', return_value=None):
            with self.assertRaisesRegex(ValueError, 'missing executable'):
                fingerprint.resolve_executable('clang', self.environ)
        self.version = b''
        with self.assertRaisesRegex(ValueError, 'empty executable version'):
            self.collect()

    def package(self, name, version):
        return SimpleNamespace(metadata={'Name': name}, version=version, files=[Path('module.py')],
                               locate_file=self.root.joinpath)

    def test_content_changes_with_stable_names_and_versions(self):
        for name in ('Include/windows.h', 'Lib/kernel32.lib', 'clang.dll', 'System32/ucrtbase.dll', 'module.py'):
            with self.subTest(name=name):
                tools = self.collect()['tools']
                (self.root / name).write_bytes(b'changed')
                key = 'pip_freeze' if name == 'module.py' else 'environment_digest'
                self.assertNotEqual(tools[key], self.collect()['tools'][key])

    def test_missing_inventory_fails_closed(self):
        (self.root / 'Include/windows.h').unlink()
        with self.assertRaisesRegex(ValueError, 'empty SDK'):
            self.collect()
        package = self.package('missing', '1')
        package.files = None
        with patch.object(fingerprint.importlib.metadata, 'distributions', return_value=[package]):
            with self.assertRaisesRegex(ValueError, 'package inventory'):
                fingerprint.package_fingerprint()

    def test_package_metadata_is_sorted_and_hashed(self):
        packages = [self.package('z', '1'),
                    self.package('a', '2')]
        with patch.object(fingerprint.importlib.metadata, 'distributions', return_value=packages):
            first = fingerprint.package_fingerprint()
        with patch.object(fingerprint.importlib.metadata, 'distributions', return_value=packages[::-1]):
            self.assertEqual(first, fingerprint.package_fingerprint())
        packages[0].version = '3'
        with patch.object(fingerprint.importlib.metadata, 'distributions', return_value=packages):
            self.assertNotEqual(first, fingerprint.package_fingerprint())

    def test_existing_receipt_is_not_overwritten(self):
        output = self.root / 'fingerprint.json'
        output.write_text('old receipt', encoding='utf-8')
        arguments = ['ci_windows_fingerprint.py', '--job', self.job, '--output', str(output)]
        diagnostics = io.StringIO()
        with (patch.object(fingerprint.sys, 'argv', arguments),
              patch.object(fingerprint, 'collect', return_value=self.collect()),
              redirect_stderr(diagnostics), self.assertRaises(SystemExit) as error):
            fingerprint.main()
        self.assertEqual(error.exception.code, 1)
        self.assertEqual(output.read_text(encoding='utf-8'), 'old receipt')
        self.assertIn('test afresh', diagnostics.getvalue())


if __name__ == '__main__':
    unittest.main()
