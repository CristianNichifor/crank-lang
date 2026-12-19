"""Resident benchmark control checks; no timing samples are executed."""
import json
from pathlib import Path, PurePosixPath, PureWindowsPath
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools.bench import benchmark_config_resident as resident


class ResidentControlTests(unittest.TestCase):
    def test_exact_oracle_fields_preserve_diagnostics_and_operational_failures(self):
        report=resident.expected_report((0,b'entries 2 section-bytes 3 key-bytes 4 value-bytes 5 digest 6\n'))
        self.assertEqual([report[name] for name in resident.FIELDS], [0,0,0,0,2,3,4,5,6])
        self.assertEqual(resident.expected_report((1,b'error duplicate-key bytes 4 9\n'))['diagnostic'],4)
        self.assertEqual(resident.expected_report((1,b'allocation failed\n'))['diagnostic'],5)
        self.assertEqual(resident.expected_report((1,b'invalid arena size\n'))['diagnostic'],6)
        with self.assertRaises(ValueError): resident.expected_report((1,b'unexpected error\n'))

    def test_archived_builder_is_a_fresh_interpreter_and_lto_is_explicit(self):
        for root in (PurePosixPath('/work space'), PureWindowsPath('C:/work space')):
            with self.subTest(root=root):
                snapshot, wrapper, output = (root / name for name in ('baseline', 'wrapper.crk', 'out'))
                command = resident.build_command(snapshot, wrapper, output, 'full')
                self.assertEqual(command, [
                    sys.executable, str(Path(resident.__file__).resolve()), '_build',
                    str(snapshot), str(wrapper), str(output), 'full',
                ])
        with self.assertRaises(ValueError):
            resident.build_command('/baseline', '/wrapper', '/out', 'thin')

    def test_seeded_pairs_stay_adjacent_for_each_input_and_round(self):
        jobs=resident.paired_jobs()
        self.assertEqual(jobs,resident.paired_jobs())
        self.assertEqual(len(jobs),30)
        for first,second in zip(jobs[::2],jobs[1::2]):
            self.assertEqual(first[:2],second[:2])
            self.assertEqual({first[2],second[2]},{'baseline','candidate'})

    def test_runner_checks_every_call_and_untimed_boundary(self):
        expected=resident.expected_report((0,b'entries 0 section-bytes 0 key-bytes 0 value-bytes 0 digest 1\n'))
        command=resident.runner_command('/out','/input',expected,warmups=1,calls=1)
        good=[{**expected,'call':i,'warmup':i==0,'timed':False,'elapsed_ns':0,'live':0} for i in range(2)]
        for records in (good,[{**good[0],'live':1},good[1]],[good[0],{**good[1],'entries':1}],
                        [good[0],{**good[1],'elapsed_ns':1}],good[:1]):
            with self.subTest(records=records), patch.object(resident.arena,'command',return_value=
                    subprocess.CompletedProcess(command,0,b'\n'.join(json.dumps(row).encode() for row in records),b'')):
                if records==good:self.assertEqual(resident.checked_runner(command),good)
                else:
                    with self.assertRaises(AssertionError):resident.checked_runner(command)

    def test_verified_tool_recheck_preserves_lld_invocation_alias(self):
        with tempfile.TemporaryDirectory() as temporary:
            dest=Path(temporary)
            (dest/'snapshots').mkdir()
            (dest/'snapshots/baseline.tar').write_bytes(b'archive')
            wrapper=dest/'resident.crk'
            wrapper.write_bytes(b'wrapper')
            state={'dirty':'','head':'commit','sources':{}}
            tools={'ld.lld':{'path':'/tools/lld','invocation':'/tools/ld.lld','sha256':'binary','version':'LLD'}}
            report={'source_state':state,'tools':tools,'variants':{name:{'artifacts':{}} for name in ('baseline','candidate')},
                    'snapshots':{name:{'sources':{}} for name in ('baseline','candidate')},'workloads':{},
                    'wrapper':{'path':str(wrapper),'sha256':resident.arena.sha(b'wrapper')},'oracle_fingerprint':'corpus'}
            report['snapshots']['baseline']['archive_sha256']=resident.arena.sha(b'archive')
            (dest/'verification.json').write_text(json.dumps(report))
            with patch.object(resident.controlled,'state',return_value=state), \
                 patch.object(resident.controlled,'tool_pins',return_value=tools) as recheck, \
                 patch.object(resident.controlled,'pins',return_value={}), \
                 patch.object(resident,'inventory',return_value={}), \
                 patch.object(resident.arena,'verification_fingerprint',return_value='corpus'):
                self.assertEqual(resident.assert_verified(dest),report)
            recheck.assert_called_once_with({'ld.lld':'/tools/ld.lld'})


if __name__=='__main__':unittest.main()
