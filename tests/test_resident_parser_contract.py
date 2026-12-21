"""Independent resident-input ownership, oracle, and same-library recovery checks."""
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

from tools.bench import benchmark_config_resident as resident
from tools.bench.benchmark_config_arena import verification_cases


@unittest.skipUnless(shutil.which('clang'), 'native compiler required')
class ResidentParserContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.output = Path(cls.temporary.name) / 'native'
        build = subprocess.run(resident.build_command(resident.ROOT,resident.WRAPPER,cls.output),
                               capture_output=True,text=True,timeout=60)
        if build.returncode: raise AssertionError(f'resident build exited {build.returncode}:\n{build.stderr}')
        cls.parser = resident.ResidentLibrary(cls.output)
        cls.addClassCleanup(cls.parser.close)

    def expected(self,status,wire):
        report={name:0 for name in resident.FIELDS}
        report.update(status=status,live=0)
        if status==0:
            match=re.fullmatch(rb'entries (\d+) section-bytes (\d+) key-bytes (\d+) value-bytes (\d+) digest (\d+)\n',wire)
            self.assertIsNotNone(match)
            for field,value in zip(('entries','section_bytes','key_bytes','value_bytes','digest'),match.groups()):
                report[field]=int(value)
        else:
            match=re.fullmatch(rb'error (invalid-utf8|syntax|invalid-escape|duplicate-key) bytes (\d+) (\d+)\n',wire)
            self.assertIsNotNone(match)
            report.update(diagnostic={b'invalid-utf8':1,b'syntax':2,b'invalid-escape':3,b'duplicate-key':4}[match[1]],start=int(match[2]),end=int(match[3]))
        return report

    def test_complete_oracle_in_one_loaded_library(self):
        cases=verification_cases()
        self.assertEqual(len(cases),223)
        for wire,(status,stdout) in cases.items():
            with self.subTest(wire=wire[:50]):
                self.assertEqual(self.parser.evaluate(wire),self.expected(status,stdout))

    def test_alternating_inputs_diagnostics_and_empty_reset_every_field(self):
        # Obtain oracle outputs from the independent corpus rather than from
        # evaluator fields, and retain every host backing across later calls.
        selected=list(verification_cases().items())
        success=next((w,e) for w,e in selected if e[0]==0 and w)
        failure=next((w,e) for w,e in selected if e[0]!=0)
        original=[]
        for wire,expected in [success,failure,(b'',(0,b'entries 0 section-bytes 0 key-bytes 0 value-bytes 0 digest 1\n')),failure,success]*2:
            self.assertEqual(self.parser.evaluate(wire),self.expected(*expected))
            original.append((self.parser.inputs[-1],wire))
        for backing,wire in original:
            self.assertEqual(bytes(backing[:len(wire)]),wire)

    def test_operational_failure_and_partial_parse_oom_recover_without_live_owners(self):
        one=b'a="x"\n';two=one+b'b="y"\n'
        def failed(code):return {**dict.fromkeys(resident.FIELDS,0),'status':1,'diagnostic':code,'live':0}
        self.assertEqual(self.parser.evaluate(two,0),failed(6))
        self.assertEqual(self.parser.evaluate(two,1),failed(5))
        partial_budget=None
        for budget in range(256,4097,16):
            first=self.parser.evaluate(one,budget)
            if first['status']==0 and self.parser.evaluate(two,budget)['diagnostic']==5:
                partial_budget=budget
                break
        self.assertIsNotNone(partial_budget,'a second entry must require additional arena storage')
        for _ in range(3):
            self.assertEqual(self.parser.evaluate(two,partial_budget),failed(5))
            result=self.parser.evaluate(two)
            self.assertEqual((result['status'],result['entries'],result['live']),(0,2,0))
            self.assertEqual(self.parser.evaluate(b''),{**dict.fromkeys(resident.FIELDS,0),'digest':1,'live':0})
