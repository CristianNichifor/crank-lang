"""Check KV answers, append history and recovery on every available native port."""
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools.bench import benchmark_programs as bench

TOOLS = {k: shutil.which(k) for k in ('clang', 'rustc', 'go', 'node', 'zig')}


def native_engines(tools):
    engines = ['unified-release', 'c']
    if tools['rustc']:
        engines.append('rust')
    if tools['go'] and bench.kv_go_supported(tools['go']):
        engines.append('go')
    # Zig's file adapter uses POSIX openat and libc.
    if tools['zig'] and os.name == 'posix':
        engines.append('zig')
    return engines


class CaseTests(unittest.TestCase):
    def test_only_compatible_go_is_selected_for_kv(self):
        tools = dict(rustc='rustc', go=None, zig=None)
        baseline = ['unified-release', 'c', 'rust']
        with patch.object(bench, 'kv_go_supported', side_effect=[False, True]) as supported:
            self.assertEqual(native_engines(tools), baseline)
            supported.assert_not_called()
            tools['go'] = '/local/go'
            self.assertEqual(native_engines(tools), baseline)
            supported.assert_called_once_with(tools['go'])
            self.assertEqual(native_engines(tools), baseline + ['go'])

    def test_a_case_with_arguments_and_files_runs_in_a_folder_of_its_own(self):
        case = bench.Case('named', b'in', b'', 0, ('f', 'g'), (('f', b'one '), ('g', b'two ')))
        listing = "sys.stdout.buffer.write(('\\n'.join(sorted(os.listdir())) + '\\n').encode())"
        probe = [sys.executable, '-c', (
            "import os, sys, pathlib; "
            "data = b''.join(pathlib.Path(f).read_bytes() for f in sys.argv[1:]); "
            "sys.stdout.buffer.write(data + sys.stdin.buffer.read() + b'\\n'); "
            + listing + "; pathlib.Path('h').write_bytes(b'made')"
        )]
        run = bench.run_case(probe, case)
        self.assertEqual((run.returncode, run.stdout), (0, b'one two in\nf\ng\n'))
        again = bench.run_case([sys.executable, '-c', 'import os, sys; ' + listing], case)
        self.assertEqual((again.returncode, again.stdout), (0, b'f\ng\n'))
        self.assertEqual(case.metadata()['args'], ['f', 'g'])
        self.assertEqual(sorted(case.metadata()['files']), ['f', 'g'])
        self.assertNotIn('args', bench.Case('plain', b'', b'').metadata())

    def test_batch_reads_across_a_log_flush_and_keeps_each_version(self):
        case = bench.kv_longest_value()
        self.assertNotIn(case.name, bench.SIZES)
        self.assertEqual(case.status, 0)
        value = b'x' * (1 << 20)
        self.assertEqual(case.stdout, (value + b'\n') * 2 + b'1\n1\n2\n3\n')
        record = bench.kv_oracle.record
        expected = (bench.kv_oracle.store({b'v': value}) + record(b'w', b'1') +
                    record(b'pad', b'p' * 65536) + record(b'w', b'2') +
                    record(b'w', deleted=True) + record(b'w', b'3'))
        self.assertEqual(case.final_files, ((bench.KV_STORE, expected),))

    def test_the_model_answers_as_the_format_says(self):
        held = {b'a': b'1'}
        self.assertEqual(bench.kv_oracle.batch(held, b'get a\nset b x y\nget b\ndelete a\nget a'), (1, b'1\nx y\n'))
        self.assertEqual(held, {b'b': b'x y'})


@unittest.skipUnless(TOOLS['clang'], 'clang required')
class WorkloadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.folder = Path(temp.name)
        commands = bench.build_commands('kv', cls.folder, TOOLS)
        cls.engines = native_engines(TOOLS)
        env = dict(os.environ, GOTOOLCHAIN='local', GOWORK='off', GOFLAGS='',
                   ZIG_GLOBAL_CACHE_DIR=str(cls.folder / 'zig-global'),
                   ZIG_LOCAL_CACHE_DIR=str(cls.folder / 'zig-local'))
        # Build once per port for the generated cases, repair and transcript.
        # The separate competitor job also measures optimized Zig builds.
        if 'zig' in cls.engines:
            commands['zig'][commands['zig'].index('ReleaseSafe')] = 'Debug'
        for key in cls.engines:
            (cls.folder / key).mkdir()
            bench.command(commands[key], env=env, timeout=300)

    def test_every_case_on_available_programs(self):
        for case in bench.kv():
            for key in self.engines:
                with self.subTest(case=case.name, key=key):
                    run = bench.run_case([bench.artifact(self.folder, key)], case)
                    self.assertEqual((run.returncode, run.stdout), (case.status, case.stdout), run.stderr[-400:])
                    bench.check_files(case, run, key)

    def test_repair_replaces_the_file_then_retries_the_write(self):
        kept = bench.kv_oracle.store({b'old': b'1'})
        last = bench.kv_oracle.record(b'cut', b'off')
        expected = kept + bench.kv_oracle.record(b'new', b'2')
        # A partial header, a complete header with a short body and zero padding.
        for key in self.engines:
            for tail in (last[:7], last[:-1], bytes(32)):
                with self.subTest(key=key, tail=tail), tempfile.TemporaryDirectory() as folder:
                    path = Path(folder) / 's.kv'
                    path.write_bytes(kept + tail)
                    run = bench.subprocess.run([bench.artifact(self.folder, key), path.name, 'set', 'new', '2'],
                                               cwd=folder, input=b'', capture_output=True, timeout=60)
                    self.assertEqual((run.returncode, run.stdout, run.stderr),
                                     (0, b'', b'kv: dropped an unfinished write at the end of the store\n'))
                    self.assertEqual(path.read_bytes(), expected)
                    self.assertEqual(list(path.parent.iterdir()), [path])

    def test_command_transcript_and_store_after_each_step(self):
        script = b'set a 1\nget a\nget none\ndelete a\nset b two words\nset c \ndelete none\nlist\nget b\n'
        errors = (b'kv: line 3: no such key\nkv: line 7: no such key\n'
                  b'kv: line 8: a line is: get KEY, set KEY VALUE or delete KEY\n'
                  b'kv: the batch stopped there; what came before that line is kept\n')
        usage = b'kv: usage: kv FILE get KEY | set KEY VALUE | delete KEY | list | compact | batch\n'
        bad_key = b'kv: a key is 1 to 255 bytes of UTF-8 without spaces and control characters\n'
        status, stdout, batch = bench.kv_oracle.effects(None, script, 'batch')
        updated = batch + bench.kv_oracle.record(b'd', b'x')
        removed = updated + bench.kv_oracle.record(b'c', deleted=True)
        compact = bench.kv_oracle.store({b'b': b'two words', b'd': b'x'})
        steps = [
            (('batch',), status, stdout, errors, batch),
            (('get', 'c'), 0, b'\n', b'', batch),
            (('set', 'd', 'x'), 0, b'', b'', updated),
            (('delete', 'c'), 0, b'', b'', removed),
            (('get', 'q'), 1, b'', b'kv: no such key\n', removed),
            (('compact',), 0, b'', b'', compact),
            (('list',), 0, b'b\nd\n', b'', compact),
            (('set', 'a b', '1'), 2, b'', bad_key, compact),
            (('nope',), 2, b'', usage, compact),
            ((), 2, b'', usage, compact),
        ]
        for key in self.engines:
            with self.subTest(key=key), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / 's.kv'
                for words, status, stdout, stderr, image in steps:
                    run = bench.subprocess.run([bench.artifact(self.folder, key), path.name, *words],
                                               cwd=folder, input=script if words == ('batch',) else b'',
                                               capture_output=True, timeout=60)
                    self.assertEqual((run.returncode, run.stdout, run.stderr), (status, stdout, stderr), words)
                    self.assertEqual(list(path.parent.iterdir()), [path], words)
                    self.assertEqual(path.read_bytes(), image, words)


if __name__ == '__main__':
    unittest.main()
