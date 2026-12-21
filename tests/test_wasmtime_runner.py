"""Standalone runner evidence safeguards and focused read-only feature corpus."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

from crank_lang.backends.shared.wasi_target import wasm_imports

HAS_WASMTIME=importlib.util.find_spec('wasmtime') is not None
if HAS_WASMTIME:
    from scripts import check_wasmtime as runner


class Trap(Exception):
    trap_code = 'UNREACHABLE'


class BuiltPrograms(unittest.TestCase):
    """The runner stops at the first program that does not build, and only CI has Wasmtime."""

    def load_runner(self):
        engine = types.SimpleNamespace(__file__='none', Trap=Trap, TrapCode=types.SimpleNamespace(UNREACHABLE=Trap.trap_code))
        path = Path(__file__).resolve().parents[1] / 'scripts/check_wasmtime.py'
        spec = importlib.util.spec_from_file_location('check_wasmtime_without_engine', path)
        script = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, wasmtime=engine), patch.object(sys, 'path', list(sys.path)):
            spec.loader.exec_module(script)
        return script

    def test_windows_component_host_uses_an_import_library(self):
        script = self.load_runner()
        for architecture, machine in [('AMD64', 'x64'), ('ARM64', 'arm64')]:
            with self.subTest(architecture=architecture), tempfile.TemporaryDirectory() as folder:
                native = Path(folder)
                with patch.object(sys, 'platform', 'win32'), patch.object(script.platform, 'machine', return_value=architecture), \
                        patch.object(script.subprocess, 'run') as command:
                    host, link = script.component_host_link(native)
                command.assert_called_once_with(['lld-link', '/lib', f'/machine:{machine}', '/def:host.def', '/out:host.lib'],
                                                cwd=native, check=True, timeout=60)
                self.assertEqual((native / 'host.def').read_text().splitlines(),
                                 ['LIBRARY module.so', 'EXPORTS', 'checksum', 'grow', 'parse'])
                self.assertEqual(host, native / 'host.exe')
                self.assertEqual(link, ['-fuse-ld=lld', str(native / 'host.lib')])

    def test_every_group_builds_without_wasmtime(self):
        script = self.load_runner()

        class Guest:
            """Takes every call as answered; only the trap group looks at an answer, the trap of at(3)."""
            def __init__(self, out):
                self.memory_limits = script.memory_limits(out / 'module.wasm')
                self.abi = json.loads((out / 'module.json').read_text())
                # What the Guest of the runner supplies; it refuses a module that wants more.
                known = {('env', name) for name in ('read', 'write', 'write_bytes', 'write_error', 'integer')}
                unknown = {tuple(item[:2]) for item in wasm_imports((out / 'module.wasm').read_bytes())} - known
                if unknown: raise AssertionError((str(out), unknown))

            def call(self, name='__run', args=(), data=b''):
                if name not in self.abi: raise KeyError(name)
                self.consumed = len(data)
                if args == (3,): raise Trap()
                return 0, b''

        class ComponentGuest:
            def __init__(self, out):
                if not (out / 'module.component.wasm').stat().st_size: raise AssertionError(str(out))

            def call(self, name, arguments): return None

        kept, checked = script.check, []

        def check(label, actual, expected):
            if label[-1] == 'memory' or label == ('component', 'native'): kept(label, actual, expected)
            checked.append(label)

        with (tempfile.TemporaryDirectory() as folder, patch.object(script, 'Guest', Guest), patch.object(script, 'check', check),
              patch.object(script, 'ComponentGuest', ComponentGuest),
              patch.object(script, 'wasi_command', lambda *args, **options: [sys.executable, '-c', '']),
              patch.object(script.importlib.metadata, 'version', lambda name: 'none'), patch('builtins.print')):
            for group in script.GROUPS:
                with self.subTest(group):
                    dest = Path(folder) / group
                    checked.clear()
                    with patch.object(sys, 'argv', ['check_wasmtime', '--group', group, '--output-dir', str(dest)]): script.main()
                    variants = json.loads((dest / 'report.json').read_text())['variants']
                    self.assertEqual({variant['backend'] for variant in variants}, {'direct', 'clang'})
                    self.assertTrue(checked)


@unittest.skipUnless(HAS_WASMTIME,'standalone Wasmtime Python bindings unavailable')
class WasmtimeRunnerTests(unittest.TestCase):
    def test_existing_evidence_is_refused_before_build_or_source_reads(self):
        with tempfile.TemporaryDirectory() as temporary:
            dest=Path(temporary);report=dest/'report.json'
            report.write_bytes(b'preserved evidence\n')
            with patch.object(sys,'argv',['check_wasmtime','--output-dir',str(dest),'--group','readonly']),patch.object(runner,'build',side_effect=AssertionError('unexpected build')):
                with self.assertRaisesRegex(SystemExit,'already holds evidence'):runner.main()
            self.assertEqual(report.read_bytes(),b'preserved evidence\n')

    def test_memory_limits_and_binary_input_oracle(self):
        with tempfile.TemporaryDirectory() as temporary:
            path=Path(temporary)/'module.wasm'
            path.write_bytes(b'\0asm\1\0\0\0\x05\x04\x01\x01\x03\x03')
            self.assertEqual(runner.memory_limits(path),[(3,3)])
            path.write_bytes(b'invalid')
            with self.assertRaisesRegex(AssertionError,'not a version 1'):runner.memory_limits(path)
        wire=runner.READONLY_INPUT
        self.assertIn(0,wire);self.assertIn(255,wire)
        self.assertGreater(len(wire),257)
        expected=f'readonly input {len(wire)} {sum(wire)%65521}\n'.encode()
        self.assertEqual(expected,runner.READONLY_INPUT_OUTPUT)

    def test_standard_error_is_kept_apart_from_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            for backend in ('clang','direct'):
                with self.subTest(backend=backend):
                    out=Path(temporary)/backend
                    runner.build(runner.ROOT,runner.ROOT/'tests/fixtures/host-streams.crk',backend,out)
                    guest=runner.Guest(out)
                    self.assertEqual(guest.call(data=b'a\0b'),(0,b'a\0bout\n'))
                    self.assertEqual(bytes(guest.errors),b'err\n')

    def test_readonly_group_real_engines_reuse_input_oom_and_preserve_evidence(self):
        with tempfile.TemporaryDirectory() as temporary:
            dest=Path(temporary)/'evidence'
            command=[sys.executable,str(runner.ROOT/'scripts/check_wasmtime.py'),'--group','readonly','--output-dir',str(dest)]
            run=subprocess.run(command,cwd=runner.ROOT,capture_output=True,text=True,timeout=180)
            self.assertEqual(run.returncode,0,run.stdout+run.stderr)
            report=json.loads((dest/'report.json').read_text())
            self.assertTrue(report['post_hashes_verified'])
            self.assertEqual(report['selected_groups'],['readonly'])
            self.assertEqual(len(report['variants']),8)
            self.assertEqual(sum(v['checked_calls'] for v in report['variants']),48)
            self.assertIn('tests/test_wasmtime_runner.py',report['sources'])
            for source,_ in runner.READONLY:self.assertIn(source,report['sources'])
            self.assertEqual(report['readonly_input_source_sha256'],runner.sha(dest/'readonly-input.crk'))
            for variant in report['variants']:
                if variant['pages'] is None:
                    self.assertEqual(variant['memory_limits'][0][1],None)
                    self.assertEqual(variant['checked_calls'],3)
                else:
                    self.assertEqual(variant['pages'],3)
                    self.assertEqual(variant['memory_limits'],[[3,3]])
                    self.assertEqual(variant['checked_calls'],15)
                    for repeat in range(3):
                        calls=variant['calls'][repeat*5:(repeat+1)*5]
                        self.assertEqual([c['status'] for c in calls],[0,0,1,0,0])
                        self.assertEqual(calls[-1]['export'],'live')
                        for index in (0,1,3,4):
                            self.assertEqual(calls[index]['consumed_bytes'],calls[index]['input_bytes'])
                        oom=calls[2]
                        self.assertEqual(oom['failed_phase'],'read' if oom['consumed_bytes']<oom['input_bytes'] else 'unknown')
                        self.assertEqual(calls[1]['output_sha256'],calls[3]['output_sha256'])
            preserved=(dest/'report.json').read_bytes()
            refused=subprocess.run(command,cwd=runner.ROOT,capture_output=True,text=True,timeout=20)
            self.assertNotEqual(refused.returncode,0)
            self.assertIn('already holds evidence',refused.stderr)
            self.assertEqual((dest/'report.json').read_bytes(),preserved)
