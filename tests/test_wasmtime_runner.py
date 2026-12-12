"""Standalone runner evidence safeguards and focused read-only feature corpus."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

HAS_WASMTIME=importlib.util.find_spec('wasmtime') is not None
if HAS_WASMTIME:
    from scripts import check_wasmtime as runner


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
