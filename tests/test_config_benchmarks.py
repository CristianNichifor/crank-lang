"""Conformance of the standalone configuration ports used for measurements."""
import base64
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tools.bench import benchmark_config as harness
from test_config_program import diagnostic, oracle, summary, vectors


PORTS = ('c', 'rust', 'go', 'zig')
INPUT_LIMIT = 64 * 1024 * 1024


def ownership_vectors():
    """Reopen same-spelling and case-distinct sections after several list grows."""
    lines = []
    entries = []
    for i in range(129):
        section = (b'Service', b'service', b'Service-1')[i % 3]
        key = f'key-{i:03d}'.encode()
        # The input reuses names; field lengths vary after escape decoding.
        value = (b'' if i % 4 == 0 else
                 bytes([65 + i % 26]) * (i % 13) + b'\n\t"\\\r' + 'é'.encode())
        encoded = value.replace(b'\\', b'\\\\').replace(b'"', b'\\"')
        encoded = encoded.replace(b'\t', b'\\t').replace(b'\r', b'\\r').replace(b'\n', b'\\n')
        lines.extend([b' [ '+section+b' ]', key+b' = "'+encoded+b'"'])
        entries.append((section,key,value))
    wire = b'\r\n'.join(lines)
    yield 'flat owned fields', wire, summary(entries)
    prefix = wire + b'\n[Service]\n'
    key = entries[0][1]
    yield 'late duplicate', prefix+key+b'=""', diagnostic('duplicate-key',len(prefix),len(prefix)+len(key))
    invalid = prefix + key + b'="bad\\'
    yield 'escape before duplicate', invalid, diagnostic('invalid-escape',len(invalid)-1,len(invalid))


def boundary_vectors():
    for boundary in (4096,65536):
        # The multibyte scalar straddles a plausible input chunk boundary.
        head = b'#' + b' ' * (boundary-2)
        wire = head + '🙂'.encode() + b'\r\nkey="z"'
        yield f'utf8 across {boundary}', wire, summary([(b'',b'key',b'z')])
        invalid = head + b'\xf4\x90\x80\x80\n'
        yield f'bad utf8 across {boundary}', invalid, diagnostic('invalid-utf8',0,len(invalid))
        head = b'#' + b' ' * (boundary-2) + b'\r\n'
        wire = head + b'bad = \r\n'
        yield f'missing value after {boundary}', wire, diagnostic('syntax',len(wire)-2,len(wire)-2)
        wire = head + b'# ignored\x7f\0\rbad'
        pos = wire.rindex(b'\r')
        yield f'bare CR after {boundary}', wire, diagnostic('syntax',pos,pos+1)
    # Mix owned name and value sizes, including a key over 64 KiB.
    key = b'x-' + b'k'*65536
    payload = (b'#' + '𐀀'.encode() + b'\t') * 131
    encoded = payload.replace(b'\t',b'\\t')
    wire = key + b'="' + encoded + b'"'
    yield 'long owned key and escaped value', wire, summary([(b'',key,payload)])
    tail = wire + b'\n' + key + b'=""'
    yield 'long duplicate span', tail, diagnostic('duplicate-key',len(wire)+1,len(wire)+1+len(key))


class HarnessChecks(unittest.TestCase):
    def test_verification_checks_all_variants_and_repeated_guest_calls(self):
        cases = {b'x': (0, b'ok'), b'y': (1, b'bad')}
        workloads = {name: (b'x', cases[b'x']) for name in ('small', 'medium', 'large')}
        variants = ('unified-native', 'c', 'rust', 'go', 'zig', 'direct-wasm', 'clang-wasm')
        dest, tools = Path('/unused'), {}
        with patch.object(harness, 'verification_cases', return_value=cases), \
                patch.object(harness, 'workloads', return_value=workloads), \
                patch.object(harness, 'build_commands', return_value=dict.fromkeys(variants)), \
                patch.object(harness, 'execute') as execute:
            counts = harness.verify(dest, tools)
        for key in variants:
            calls = [call.args[2:] for call in execute.call_args_list if call.args[1] == key]
            expected = [(tools, wire, result) for wire, result in cases.items()]
            if key in harness.WASM:
                expected += [(tools, wire, result, 3) for wire, result in workloads.values()]
            self.assertEqual(calls, expected)
            self.assertEqual(counts[key], len(cases) + (12 if key in harness.WASM else 0))

    def test_sized_datasets_match_the_byte_grammar(self):
        datasets = harness.workloads()
        self.assertEqual(datasets, harness.workloads())
        self.assertEqual(set(datasets), {'small','medium','large'})
        for label, count in [('small',32), ('medium',256), ('large',2048)]:
            with self.subTest(label=label):
                wire, expected = datasets[label]
                self.assertEqual(oracle(wire), expected)
                self.assertTrue(expected[1].startswith(f'entries {count} '.encode()))

    def test_status_stdout_and_input_consumption_are_checked(self):
        dest, wire, expected = Path('/unused'), b'!', (1,b'error syntax bytes 0 1\n')
        native_failures = [(0,expected[1]), (1,expected[1].rstrip()), (1,b'extra'+expected[1])]
        for status, output in native_failures:
            run = subprocess.CompletedProcess([],status,output,b'')
            with self.subTest(status=status,output=output), patch.object(harness,'command',return_value=run):
                with self.assertRaises(AssertionError):
                    harness.execute(dest,'c',{},wire,expected)
        record = {'status':1,'stdout_base64':base64.b64encode(expected[1]).decode(),'consumed_bytes':1}
        for change in ({'status':0},{'stdout_base64':''},{'consumed_bytes':0}):
            run = subprocess.CompletedProcess([],0,json.dumps({**record,**change}).encode(),b'')
            with self.subTest(change=change), patch.object(harness,'command',return_value=run):
                with self.assertRaises(AssertionError):
                    harness.execute(dest,'direct-wasm',{'node':'node'},wire,expected)


class ConfigBenchmarkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.folder = Path(temp.name)
        tools = harness.discover_tools()
        commands = harness.build_commands(cls.folder, tools)
        env = harness.environment(cls.folder)
        # Reuse the caller's compiler caches when running under the unit gate.
        for key in ('GOCACHE','ZIG_GLOBAL_CACHE_DIR'):
            if key in os.environ:
                env[key] = os.environ[key]
        cls.programs = {}
        for port in PORTS:
            executable = harness.artifact(cls.folder,port)
            executable.parent.mkdir(parents=True,exist_ok=True)
            result = subprocess.run(commands[port],env=env,capture_output=True,timeout=180)
            if result.returncode:
                raise RuntimeError(f'{port} build failed: {result.stderr.decode(errors="replace")}')
            cls.programs[port] = executable

    def test_existing_oracle_and_boundary_vectors(self):
        cases = [(f'config oracle {i}', wire, expected) for i,(wire,expected) in enumerate(vectors())]
        cases.extend(ownership_vectors())
        cases.extend(boundary_vectors())
        for label, wire, expected in cases:
            self.assertEqual(oracle(wire),expected,label)
            for port, program in self.programs.items():
                with self.subTest(port=port,case=label):
                    run = subprocess.run([program],input=wire,capture_output=True,timeout=30)
                    self.assertEqual((run.returncode,run.stdout),expected,run.stderr)

    def test_input_limit_and_input_read_failure(self):
        # The sparse file is a valid full-line comment containing NULs.
        # At exactly 64 MiB the final one-byte read must observe EOF.
        with tempfile.TemporaryFile() as source:
            source.write(b'#')
            source.truncate(INPUT_LIMIT)
            for size, expected in [(INPUT_LIMIT,summary([])), (INPUT_LIMIT+1,(1,b'allocation failed\n'))]:
                source.truncate(size)
                for port, program in self.programs.items():
                    with self.subTest(port=port,size=size):
                        source.seek(0)
                        run = subprocess.run([program],stdin=source,capture_output=True,timeout=30)
                        self.assertEqual((run.returncode,run.stdout),expected,run.stderr)
        directory_fd = os.open(self.folder,os.O_RDONLY)
        try:
            for port, program in self.programs.items():
                with self.subTest(port=port,case='directory stdin'):
                    run = subprocess.run([program],stdin=directory_fd,capture_output=True,timeout=30)
                    self.assertEqual((run.returncode,run.stdout),(1,b'input read failed\n'),run.stderr)
        finally:
            os.close(directory_fd)
