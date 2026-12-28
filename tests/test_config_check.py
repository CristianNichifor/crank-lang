"""The config checker agrees with its oracle on every backend."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from tests.program_runs import Interpreted, wasm_runs
from tools.bench import benchmark_programs as bench

TOOLS = {k: shutil.which(k) for k in ('clang', 'rustc', 'go', 'node', 'zig')}
ENGINES = ('unified-debug', 'unified-release', 'clang-wasm', 'direct-wasm')
APPLICATION = bench.ROOT / 'applications' / 'config_check'
# The interpreter is slow: a few cases, each of the kinds of answer.
INTERPRETED = ('space-changed-7', 'space-runs', 'space-different-7', 'column-reuse',
               'space-good-10', 'space-fault-19', 'space-eof-32', 'space-vt', 'space-high-8a-7',
               'string-mixed-64', 'string-key-256', 'string-control-7') + bench.CONFIG_INTERPRETED


def scanner_cases():
    """Exercise JSON whitespace independently of the timed competitor inputs."""
    # Run the same lengths between tokens, inside arrays and at both ends.
    # Only LF advances the line. A tab or CR adds one column, as does each
    # character of the multibyte string before the fault on the same line.
    tokens = (b'', b'{', b'"name"', b':', '"é😀"'.encode(), b',', b'"port"', b':', b'80', b',',
              b'"tags"', b':', b'[', b'"a"', b',', b'"b"', b']', b',', b'"limits"', b':',
              b'{', b'"memory"', b':', b'1', b'}', b'}', b'')
    prefix = b''.join(tokens[:8])
    # Two scalar bytes precede the first eight-byte block.
    for n in (0, 1, 7, 8, 9, 10, 11, 15, 16, 17, 18, 19, 31, 32, 33, 63, 64, 65, 4097):
        mixed = (b' \t\r\n\n \r\t' * (n // 8 + 1))[:n]
        yield bench.config_case(f'space-good-{n}', mixed.join(tokens))
        yield bench.config_case(f'space-eof-{n}', mixed)
        # One schema error followed by a syntax error after another run.
        yield bench.config_case(f'space-fault-{n}', mixed + prefix + b' ' * n + b'0,' + mixed + b'?')

    # Invalid separators with enough real blanks after them to catch a
    # scanner that skips the rest of a block after the first invalid byte.
    for offset, (name, invalid) in enumerate((
        ('nul', b'\0'), ('vt', b'\v'), ('ff', b'\f'), ('backspace', b'\b'),
        ('nbsp', '\u00a0'.encode()), ('unicode', '\u2003'.encode()), ('high', b'\xff'), ('control', b'\x1f'),
    )):
        gap = b'\n' * 8 + b' ' * offset + invalid + b' ' * 16
        yield bench.config_case(f'space-{name}', prefix + gap + b''.join(tokens[8:]))

    for lane in range(8):
        before = prefix + b'\t\r' + b' ' * lane
        # After two identical blocks, changing just one lane must end
        # the run. Only line feeds before the offending byte count.
        block = b'\n\r \t\n \n '
        changed = block[:lane] + b'\v' + block[lane + 1:]
        yield bench.config_case(f'space-changed-{lane}', prefix + b'  ' + block * 2 + changed + block)
        swapped = block[:lane] + (b' ' if block[lane] == 10 else b'\n') + block[lane + 1:]
        yield bench.config_case(f'space-swapped-{lane}', prefix + b'  ' + block * 3 + swapped * 2 + b'?')
        # Rotate all four kinds of whitespace independently of identical
        # runs. Leave several words after the fault, with different LF counts.
        varied = b'\r\n\t   \t ' + b' \r\t\r \t \r' + b'\n\n \n\t\r \n'
        gap = b'  ' + varied * 3 + b'\r' * lane + b'\f' + varied
        yield bench.config_case(f'space-different-{lane}', prefix + gap)
        # The last LF can be anywhere in a complete word. A later word
        # without an LF must preserve the position it established.
        yield bench.config_case(f'space-last-lf-{lane}', before + b'\n' + b' ' * (15 - lane) + b'?')
        # Each high-bit lookalike must stop the scan. The LF after the
        # offending byte must never contribute to the diagnostic position.
        for blank in b' \r\n\t':
            high = blank | 0x80
            wire = before + bytes([high]) + b'\n' * 8 + b''.join(tokens[8:])
            yield bench.config_case(f'space-high-{high:02x}-{lane}', wire)

    document = b''.join(tokens)
    # Nonempty runs without LF must retain the preceding run's last line start.
    runs = b'  ' + b'\r\n' * 24 + b'\t' * 48 + b'\n\n   \t  ' * 3 + b' ' * 23
    # Repeated reports share a UTF-8 prefix, then move to another line.
    # Missing fields share the offset of the closing brace.
    members = '"é": "😀",\t"中": 0,\r"é": 1,'.encode()
    yield bench.config_case('column-reuse', b'{' + b' ' * 128 + members + runs + members + b'"port":0}')
    yield bench.config_case('column-long-line', b'{' + b' ' * 4096 + members * 25 + b'"port":0}')
    yield bench.config_case('space-runs', prefix + runs + b'?')
    yield bench.config_case('space-lf-end', prefix + b' \n' * 32 + b'?')
    yield bench.config_case('space-lf-column', prefix + b'\n' * 65 + b'\r\t ' + b'?')
    yield bench.config_case('space-trailing', document + b'\r\n' * 32 + b'\t\v')
    yield bench.config_case('space-before-cut', prefix + b'\t' * 65)


def string_cases():
    """Compare fast ASCII runs and transitions back to the full JSON string grammar."""
    start = b'{"name":"'
    end = b'","port":80,"limits":{"memory":1}}'
    for n in (7, 8, 9, 15, 16, 17, 31, 32, 33, 63, 64, 65):
        yield bench.config_case(f'string-ascii-{n}', start + b'x' * n + end)

    # Count decoded characters across raw UTF-8, escaped quotes, a backslash
    # and a surrogate pair. Resume the plain run after each transition.
    for n in (63, 64, 65):
        text = 'a' * 16 + 'é' + 'b' * 8 + '"\\😀' + 'z' * (n - 28)
        encoded = json.dumps(text).replace(r'\u00e9', 'é').encode()
        yield bench.config_case(f'string-mixed-{n}', start[:-1] + encoded + end[1:])

    # The first two keys have the same decoded bytes but different source
    # lengths. The third differs only at its last byte.
    for size in (255, 256, 257):
        plain = b'k' * size
        yield bench.config_case(f'string-ascii-key-{size}', b'{"' + plain + b'":0,"' + plain + b'":1}')
        key = 'k' * (size - 5) + '😀x'
        keys = (json.dumps(key, ensure_ascii=False), json.dumps(key), json.dumps(key[:-1] + 'y'))
        members = ','.join(k + ':0' for k in keys)
        yield bench.config_case(f'string-key-{size}', ('{' + members + ',"name":"ok","port":1,"limits":{"memory":1}}').encode())

    for lane, control in enumerate(b'\0\x01\b\t\n\f\r\x1f'):
        # Leave enough printable bytes on both sides for complete word loads.
        wire = start + b'x' * (16 + lane) + bytes([control]) + b'y' * 16 + end
        yield bench.config_case(f'string-control-{lane}', wire)
    for name, tail in (
        ('cut', b''), ('cut-escape', b'\\'), ('cut-pair', br'\ud83d\ude'),
        ('bad-hex', br'\u0g00'), ('bad-utf8', b'\xf0\x9f\x98"'), ('bare-quote', b'"more"'),
    ):
        # Keep scanning for syntax errors even after the key buffer fills.
        yield bench.config_case(f'string-{name}', start + b'x' * 257 + tail)


def crank(*args, data=b''):
    return subprocess.run([sys.executable, bench.ROOT / 'crank', *args], input=data, capture_output=True, timeout=300)


class ConfigInterpreterCliTests(unittest.TestCase):
    def test_arguments_and_config_errors_have_distinct_statuses(self):
        for flag, status in (('--help', 0), ('--bad', 2), ('--json', 1)):
            with self.subTest(flag=flag):
                proc = crank('run', APPLICATION / 'main.crk', '--', flag, data=b'?')
                self.assertEqual(proc.returncode, status, proc.stderr)
                if flag == '--help':
                    self.assertTrue(proc.stdout.startswith(b'usage: config_check'))
                elif flag == '--bad':
                    self.assertEqual(proc.stdout, b'')
                    self.assertIn(b'usage: config_check', proc.stderr)
                else:
                    self.assertEqual(json.loads(proc.stdout), {
                        'level': 'error', 'message': 'unexpected character',
                        'fields': {'line': '1', 'column': '1'}})


class ConfigPermissionsTests(unittest.TestCase):
    def test_named_file_requires_explicit_path_authority(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('main.crk', 'syntax.crk'):
                shutil.copyfile(APPLICATION / name, root / name)
            (root / 'crank.toml').write_text('[permissions]\nproject = ["files", "input", "output", "args"]\n')
            proc = crank('check', root / 'main.crk')
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn(b'E410', proc.stderr)
            self.assertIn(b'anywhere', proc.stderr)


@unittest.skipUnless(TOOLS['clang'] and TOOLS['node'], 'clang and node required')
class ConfigCheckTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.folder = Path(temp.name)
        commands = bench.build_commands('config-check', cls.folder, TOOLS)
        for key in ENGINES:
            (cls.folder / key).mkdir()
            bench.command(commands[key], timeout=300)
        cls.cases = {case.name: case for case in bench.config_check() if case.name != 'large'}
        cls.cases.update((case.name, case) for case in scanner_cases())
        cls.cases.update((case.name, case) for case in string_cases())

    def test_every_backend_matches_the_oracle(self):
        cases = list(self.cases.values())
        runs = {key: wasm_runs(bench.artifact(self.folder, key), [case.data for case in cases], TOOLS['node'])
                for key in ENGINES if key in bench.WASM}
        for at, case in enumerate(cases):
            for key in ENGINES:
                with self.subTest(case=case.name, engine=key):
                    if key in runs:
                        status, output, whole = runs[key][at]
                        bench.check_outcome(case, status, output, key)
                        self.assertTrue(whole, 'input not fully read')
                    else: bench.execute(self.folder, key, case, TOOLS)

    def test_interpreter_matches_the_oracle(self):
        interpreted = Interpreted(bench.source_path('config-check'), 20_000_000)
        for name in INTERPRETED:
            case = self.cases[name]
            with self.subTest(case=name):
                status, output, _ = interpreted.run(given=case.data)
                bench.check_outcome(case, status, output, 'interpreter')
        run = crank('run', bench.source_path('config-check'), '--steps', '20000000', data=case.data)
        bench.check_outcome(case, run.returncode, run.stdout, 'crank run')

    def test_native_reads_the_named_file(self):
        good, bad = self.cases['good'], self.cases['wrong-types']
        good_file, bad_file = self.folder / 'good.json', self.folder / 'bad.json'
        good_file.write_bytes(good.data)
        bad_file.write_bytes(bad.data)
        for key in ('unified-debug', 'unified-release'):
            program = bench.artifact(self.folder, key)
            for args, status, out, err in (
                    ([good_file], 0, b'', b''),
                    ([bad_file], 1, bad.stdout, b''),
                    ([self.folder / 'missing'], 2, b'', b'no such file or directory'),
                    ([self.folder], 2, b'', b'directory'),
                    ([good_file, good_file], 2, b'', b'usage: config_check [file]')):
                with self.subTest(engine=key, args=args):
                    run = subprocess.run([program, *args], stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
                    self.assertEqual((run.returncode, run.stdout), (status, out))
                    self.assertIn(err, run.stderr.lower())

    def test_cli_validates_arguments_before_reading_input(self):
        good = self.cases['good'].data
        (self.folder / '--help').write_bytes(good)
        for key in ('unified-debug', 'unified-release'):
            program = bench.artifact(self.folder, key)
            def run(*args, data=b'bad JSON'):
                return subprocess.run([program, *args], input=data, cwd=self.folder,
                                      capture_output=True, timeout=60)
            for flag in ('-h', '--help'):
                with self.subTest(engine=key, flag=flag):
                    proc = run(flag)
                    self.assertEqual((proc.returncode, proc.stderr), (0, b''))
                    self.assertIn(b'usage: config_check', proc.stdout)
                    self.assertIn(b'Exit 0', proc.stdout)
            for args in [('',), ('--',), ('--bad',), ('--help', 'extra'), ('--', '', 'second')]:
                with self.subTest(engine=key, args=args):
                    proc = run(*args, data=good)
                    self.assertEqual((proc.returncode, proc.stdout), (2, b''))
                    self.assertIn(b'usage: config_check', proc.stderr)
            for proc in (run('--', '--help'), run('-', data=good)):
                self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, b'', b''))

    def test_json_diagnostics_are_bounded_and_keep_exit_status(self):
        literal = self.folder / '--json'
        literal.write_bytes(b'\n  ?')
        many = b'{' + b','.join(b'"unknown%d":0' % i for i in range(120)) + b'}'
        for key in ('unified-debug', 'unified-release'):
            program = bench.artifact(self.folder, key)

            def run(*args, data=b''):
                return subprocess.run([program, '--json', *args], input=data, cwd=self.folder,
                                      capture_output=True, timeout=60)

            with self.subTest(engine=key):
                good = run('-', data=self.cases['good'].data)
                self.assertEqual((good.returncode, good.stdout, good.stderr), (0, b'', b''))
                bad = run('--', '--json')
                self.assertEqual((bad.returncode, bad.stderr), (1, b''))
                self.assertEqual(bad.stdout, b'{"level":"error","message":"unexpected character",'
                                             b'"fields":{"line":"2","column":"3"}}\n')
                for args in [('--json',), ('--help',), ('a', 'b'), ('--',), ('missing.json',)]:
                    invalid = run(*args)
                    self.assertEqual((invalid.returncode, invalid.stdout), (2, b''))
                    self.assertTrue(invalid.stderr.startswith(b'config_check: '))
                for name in ('column-reuse', 'column-long-line', 'escapes', 'bad-utf8-string',
                             'duplicates', 'wrong-types', 'columns',
                             'space-runs', 'space-changed-7', 'space-fault-19', 'space-last-lf-0', 'space-high-a0-7',
                             'string-key-256', 'string-control-7', 'string-bad-utf8'):
                    case = self.cases[name]
                    result = run(data=case.data)
                    self.assertEqual((result.returncode, result.stderr), (case.status, b''))
                    expected = []
                    for row in case.stdout.decode().splitlines():
                        line, column, message = row.split(':', 2)
                        expected.append(dict(level='error', message=message.lstrip(),
                                             fields=dict(line=line, column=column)))
                    self.assertEqual([json.loads(r) for r in result.stdout.splitlines()], expected)
                capped = run(data=many)
                self.assertEqual((capped.returncode, capped.stderr), (1, b''))
                records = capped.stdout.splitlines(keepends=True)
                self.assertEqual(len(records), 101)
                self.assertTrue(all(len(r) <= 2048 for r in records))
                self.assertEqual(json.loads(records[-1])['message'], 'too many problems, giving up')

    @unittest.skipUnless(Path('/dev/full').exists(), 'requires a failing output device')
    def test_json_write_failure_takes_precedence_over_invalid_config(self):
        for key in ('unified-debug', 'unified-release'):
            with self.subTest(engine=key), open('/dev/full', 'wb') as full:
                run = subprocess.run([bench.artifact(self.folder, key), '--json'], input=b'?',
                                     stdout=full, stderr=subprocess.PIPE, timeout=60)
                self.assertEqual(run.returncode, 2)
                self.assertIn(b'output write failed', run.stderr)

    def test_unit_tests_pass_on_every_backend(self):
        run = crank('test', '--backend', 'all', APPLICATION / 'main.crk')
        self.assertEqual(run.returncode, 0, run.stdout.decode() + run.stderr.decode())
        self.assertEqual(run.stdout.count(b'tests passed'), 4)


if __name__ == '__main__':
    unittest.main()
