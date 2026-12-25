"""CI feedback contracts using tiny subprocesses, never the compiler gate."""
import io
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from scripts import ci_stream, ci_verify
from tools.checks import conformance


class ObservedBytes(io.BytesIO):
    def __init__(self, marker):
        super().__init__()
        self.marker = marker
        self.seen = threading.Event()

    def write(self, data):
        count = super().write(data)
        if self.marker in self.getvalue():
            self.seen.set()
        return count


class CIStreamTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.out_log = self.root / 'stdout.log'
        self.err_log = self.root / 'stderr.log'

    def run_child(self, code, **kwargs):
        return ci_stream.run([sys.executable, '-u', '-c', code], cwd=self.root,
                             stdout_log=self.out_log, stderr_log=self.err_log,
                             stdout=kwargs.pop('stdout', io.BytesIO()),
                             stderr=kwargs.pop('stderr', io.BytesIO()),
                             timeout=kwargs.pop('timeout', 60), **kwargs)

    def test_both_streams_arrive_before_exit_and_complete_binary_logs_survive(self):
        stdout, stderr = ObservedBytes(b'early-out'), ObservedBytes(b'early-err')
        gate = self.root / 'release'
        code = """
import os
from pathlib import Path
import time
os.write(1,b'early-out\\xff\\x00\\n')
os.write(2,b'early-err\\xfe\\x00\\n')
while not Path('release').exists(): time.sleep(.01)
os.write(1,b'O'*131072+b'last-out\\n')
os.write(2,b'E'*131072+b'last-err\\n')
"""
        results, errors = [], []
        done = threading.Event()
        def execute():
            try: results.append(self.run_child(code, stdout=stdout, stderr=stderr))
            except BaseException as error: errors.append(error)
            finally: done.set()
        worker = threading.Thread(target=execute)
        worker.start()
        try:
            self.assertTrue(stdout.seen.wait(30), 'stdout stayed buffered until exit')
            self.assertTrue(stderr.seen.wait(30), 'stderr stayed buffered until exit')
            self.assertFalse(done.is_set(), 'child exited before release')
            self.assertEqual(self.out_log.read_bytes(), b'early-out\xff\x00\n')
            self.assertEqual(self.err_log.read_bytes(), b'early-err\xfe\x00\n')
        finally:
            gate.touch()
            worker.join(30)
        self.assertFalse(worker.is_alive(), 'stream runner did not finish')
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].returncode, 0)
        self.assertEqual(results[0].child_returncode, 0)
        self.assertFalse(results[0].timed_out)
        self.assertEqual(results[0].errors, ())
        expected_out = b'early-out\xff\x00\n'+b'O'*131072+b'last-out\n'
        expected_err = b'early-err\xfe\x00\n'+b'E'*131072+b'last-err\n'
        self.assertEqual(stdout.getvalue(), expected_out)
        self.assertEqual(stderr.getvalue(), expected_err)
        self.assertEqual(self.out_log.read_bytes(), expected_out)
        self.assertEqual(self.err_log.read_bytes(), expected_err)

    def test_nonzero_child_exit_preserves_both_logs(self):
        result = self.run_child("import os;os.write(1,b'before failure\\n');os.write(2,b'reason\\n');raise SystemExit(7)")
        self.assertEqual(result.returncode, 7)
        self.assertEqual(result.child_returncode, 7)
        self.assertFalse(result.timed_out)
        self.assertEqual(self.out_log.read_bytes(), b'before failure\n')
        self.assertEqual(self.err_log.read_bytes(), b'reason\n')

    def test_heartbeat_is_visible_before_exit_without_polluting_child_logs(self):
        stderr = ObservedBytes(b'[ci] heartbeat-probe still running; nested commands may buffer output\n')
        results, errors = [], []
        code = "from pathlib import Path;import time\nwhile not Path('release').exists():time.sleep(.01)"
        def execute():
            try: results.append(self.run_child(code, stderr=stderr, heartbeat_seconds=.03, label='heartbeat-probe'))
            except BaseException as error: errors.append(error)
        worker = threading.Thread(target=execute)
        worker.start()
        try:
            self.assertTrue(stderr.seen.wait(30), 'quiet phase gave no progress heartbeat')
            self.assertTrue(worker.is_alive(), 'heartbeat arrived only after exit')
            self.assertEqual(self.out_log.read_bytes(), b'')
            self.assertEqual(self.err_log.read_bytes(), b'')
        finally:
            (self.root/'release').touch()
            worker.join(30)
        self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(results[0].returncode, 0)
        self.assertEqual(self.err_log.read_bytes(), b'')

    def test_console_failure_fails_closed_but_preserves_full_child_log(self):
        class ClosedConsole:
            def write(self, data): raise BrokenPipeError('closed console')
            def flush(self): pass
        result = self.run_child("import os;os.write(1,b'durable output\\n')", stdout=ClosedConsole())
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.child_returncode, 0)
        self.assertFalse(result.timed_out)
        self.assertTrue(any('console output' in error for error in result.errors))
        self.assertEqual(self.out_log.read_bytes(), b'durable output\n')

    @unittest.skipUnless(os.name == 'posix' and Path('/proc').is_dir(), 'Linux process-group observation')
    def test_timeout_kills_descendant_after_leader_exits_with_open_pipes(self):
        pidfile = self.root / 'descendant.pid'
        descendant = "import os,time;from pathlib import Path;Path('descendant.pid').write_text(str(os.getpid()));print('descendant ready',flush=True);time.sleep(60)"
        code = f"import os,subprocess,sys;subprocess.Popen([sys.executable,'-u','-c',{descendant!r}]);print('leader exits',os.getpid(),flush=True)"
        def alive(pid):
            try: return '\nState:\tZ' not in Path(f'/proc/{pid}/status').read_text()
            except (FileNotFoundError, ProcessLookupError): return False
        def clock():
            """The time limit passes when both have said their word and the leader has ended, however long that takes."""
            leader = re.search(rb'leader exits (\d+)\n', self.out_log.read_bytes()) if self.out_log.exists() else None
            ready = leader and b'descendant ready\n' in self.out_log.read_bytes() and not alive(int(leader[1]))
            return time.monotonic() + (60 if ready else 0)
        try:
            started = time.monotonic()
            with patch.object(ci_stream, 'time', Mock(monotonic=clock)):
                result = self.run_child(code, timeout=40)
            self.assertEqual(result.returncode, 124)
            self.assertEqual(result.child_returncode, 0)
            self.assertTrue(result.timed_out)
            self.assertTrue(pidfile.exists(), 'descendant never reached probe')
            pid = int(pidfile.read_text())
            # The kill is sent, not yet done, when run_child returns.
            limit = time.monotonic() + 30
            while alive(pid) and time.monotonic() < limit: time.sleep(0.01)
            self.assertFalse(alive(pid), 'descendant survived process-group timeout')
            self.assertLess(time.monotonic() - started, 50, 'descendant ended by itself')
            self.assertIn(b'leader exits ', self.out_log.read_bytes())
            self.assertIn(b'descendant ready\n', self.out_log.read_bytes())
        finally:
            # Clean up only this probe's descendant if a regression leaves it.
            if pidfile.exists():
                try: os.kill(int(pidfile.read_text()), signal.SIGKILL)
                except ProcessLookupError: pass


class CIPhaseTests(unittest.TestCase):
    def test_matching_hashes_preserve_success_and_empty_logs(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch.object(ci_verify, 'ROOT', root), patch.object(ci_verify, 'OUTPUT', root), \
                 patch.dict(ci_verify.COMMANDS, probe=([sys.executable, '-c', 'pass'], 2)), \
                 patch.object(ci_verify, 'sources', return_value={'source.py':'unchanged'}):
                self.assertEqual(ci_verify.phase('probe'), 0)
            evidence = json.loads((root/'probe.json').read_text())
            self.assertTrue(evidence['post_hashes_verified'])
            self.assertEqual(evidence['child_returncode'], 0)
            self.assertEqual(evidence['phase_returncode'], 0)
            self.assertFalse(evidence['timed_out'])
            self.assertEqual((root/'probe.stdout.log').read_bytes(), b'')
            self.assertEqual((root/'probe.stderr.log').read_bytes(), b'')

    def test_source_drift_fails_phase_and_retains_nonzero_child_status(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            command = [sys.executable, '-c', 'raise SystemExit(7)']
            with patch.object(ci_verify, 'ROOT', root), patch.object(ci_verify, 'OUTPUT', root), \
                 patch.dict(ci_verify.COMMANDS, probe=(command, 2)), \
                 patch.object(ci_verify, 'sources', side_effect=[{'source.py':'before'}, {'source.py':'after'}]):
                self.assertEqual(ci_verify.phase('probe'), 1)
            evidence = json.loads((root/'probe.json').read_text())
            self.assertFalse(evidence['post_hashes_verified'])
            self.assertEqual(evidence['child_returncode'], 7)
            self.assertEqual(evidence['returncode'], 1)
            self.assertEqual(evidence['command'], command)
            self.assertEqual((root/'probe.stdout.log').read_bytes(), b'')
            self.assertEqual((root/'probe.stderr.log').read_bytes(), b'')

    def test_matching_hashes_preserve_child_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            command = [sys.executable, '-c', 'raise SystemExit(7)']
            with patch.object(ci_verify, 'ROOT', root), patch.object(ci_verify, 'OUTPUT', root), \
                 patch.dict(ci_verify.COMMANDS, probe=(command, 2)), \
                 patch.object(ci_verify, 'sources', return_value={'source.py':'unchanged'}):
                self.assertEqual(ci_verify.phase('probe'), 7)
            evidence = json.loads((root/'probe.json').read_text())
            self.assertTrue(evidence['post_hashes_verified'])
            self.assertEqual(evidence['child_returncode'], 7)
            self.assertEqual(evidence['returncode'], 7)

    def test_source_pins_include_new_files_but_exclude_ignored_outputs(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            subprocess.run(['git','init','-q',str(root)], check=True)
            (root/'.gitignore').write_text('outputs/\n')
            (root/'tracked.py').write_text('original')
            subprocess.run(['git','add','.gitignore','tracked.py'], cwd=root, check=True)
            (root/'new_helper.py').write_text('new source')
            (root/'outputs').mkdir()
            (root/'outputs'/'log.txt').write_text('ignored')
            with patch.object(ci_verify, 'ROOT', root):
                before = ci_verify.sources()
                self.assertEqual(set(before), {'.gitignore','tracked.py','new_helper.py'})
                (root/'new_helper.py').write_text('changed source')
                self.assertNotEqual(before['new_helper.py'], ci_verify.sources()['new_helper.py'])


class NestedUnitLogTests(unittest.TestCase):
    def run_verify_with_unit_result(self, result):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        (root / 'examples' / 'cli').mkdir(parents=True)
        (root / 'examples' / 'cli' / 'main.crk').write_text('placeholder')

        class EmptyIR:
            functions = {"main": None}
            tests = ()

        from crank_lang.ir.pass_verify import enabled
        checks = []

        def fake_checked(path):
            checks.append(("lower", enabled()))
            return EmptyIR()

        def fake_direct(*args):
            checks.append(("direct", enabled()))

        def fake_build(_ir, destination, **_kwargs):
            checks.append(("release" if _kwargs.get("optimize") else "debug", enabled()))
            destination.mkdir(parents=True, exist_ok=True)
            return (), {}

        unit_inventory = {
            'format': 'unified.units.v1', 'expected': ['fixture.Test.test_ok'],
            'expected_occurrences': [{'raw_id': 'fixture.Test.test_ok', 'occurrence_id': 0}],
            'loader_errors': [], 'outcomes': [{
                'id': 'fixture.Test.test_ok', 'raw_id': 'fixture.Test.test_ok',
                'occurrence_id': 0, 'outcome': 'ok', 'subtests': []}],
            'fixture_events': [], 'runner_error': None,
            'complete': True, 'passed': True,
        }

        first_call = True
        def fake_command(*_args, **_kwargs):
            nonlocal first_call
            if first_call:
                first_call = False
                command_args = _args[0] if _args else []
                if any(str(value).endswith('ci_units.py') for value in command_args):
                    receipt_path = Path(command_args[command_args.index('--receipt') + 1])
                    receipt_path.parent.mkdir(parents=True, exist_ok=True)
                    receipt_path.write_text(json.dumps(unit_inventory) + '\n')
                if isinstance(result, subprocess.TimeoutExpired):
                    raise result
                return result
            return subprocess.CompletedProcess([], 0, stdout=b'{"compared":1}', stderr=b'')

        command_patch = patch.object(conformance, 'command', side_effect=fake_command)
        with patch.object(conformance, 'ROOT', root), \
             patch.object(conformance, 'DIRECT_REQUIRED', set()), \
             patch.object(conformance, 'verify_native_c_import_sanitizers', return_value=[]), \
             patch.object(conformance, 'checked', side_effect=fake_checked), \
             patch.object(conformance, 'build', side_effect=fake_build), \
             patch('crank_lang.backends.direct_wasm.direct_wasm.build', side_effect=fake_direct), command_patch:
            status = conformance.verify()
        self.assertFalse(enabled())
        if status == 0:
            self.assertEqual(checks[-4:], [("lower", True), ("direct", True),
                                           ("debug", True), ("release", True)])
        return root, status

    def test_unit_stdout_and_stderr_are_retained_for_success_and_failure(self):
        for returncode in (0, 7):
            with self.subTest(returncode=returncode):
                result = subprocess.CompletedProcess(
                    [sys.executable, '-m', 'unittest'], returncode,
                    stdout=b'unit stdout\x00\xff\n', stderr=b'unit stderr\x00\n')
                root, status = self.run_verify_with_unit_result(result)
                output = root / 'outputs' / 'conformance'
                report = json.loads((output / 'report.json').read_text())
                unit_case = next(case for case in report['results'] if case['case'] == 'compiler unit tests')
                self.assertEqual(unit_case['passed'], returncode == 0)
                self.assertEqual(status, 0 if returncode == 0 else 1)
                self.assertEqual((output / 'unit.stdout.log').read_bytes(), result.stdout)
                self.assertEqual((output / 'unit.stderr.log').read_bytes(), result.stderr)

    def test_unit_timeout_retains_partial_output_and_records_failed_case(self):
        timeout = subprocess.TimeoutExpired(
            [sys.executable, '-m', 'unittest'], 600,
            output=b'partial unit stdout\n', stderr=b'partial unit stderr\n')
        root, status = self.run_verify_with_unit_result(timeout)
        output = root / 'outputs' / 'conformance'
        report = json.loads((output / 'report.json').read_text())
        unit_case = next(case for case in report['results'] if case['case'] == 'compiler unit tests')
        self.assertEqual(status, 1)
        self.assertFalse(unit_case['passed'])
        self.assertEqual((output / 'unit.stdout.log').read_bytes(), b'partial unit stdout\n')
        self.assertEqual((output / 'unit.stderr.log').read_bytes(), b'partial unit stderr\n')

    def test_unit_timeout_without_output_preserves_empty_logs(self):
        timeout = subprocess.TimeoutExpired(['unittest'], 600)
        root, status = self.run_verify_with_unit_result(timeout)
        self.assertEqual(status, 1)
        for stream in ('stdout', 'stderr'):
            self.assertEqual((root / 'outputs' / 'conformance' / f'unit.{stream}.log').read_bytes(), b'')


if __name__ == '__main__':
    unittest.main()
