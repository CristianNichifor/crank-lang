"""Host capability tokens: minting, attenuation, rejection and the IO literal."""
import base64
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tools.checks.conformance import checked
from crank_lang.frontend.frontend import Fault, compile_source, expression_children
from crank_lang.frontend.modules import compile_path

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/exit/host-capabilities.crk'
REJECTED = {
    'host-capability-forged': 'E141',
    'host-capability-forged-host': 'E141',
    'host-capability-compared': 'E141',
    'host-capability-mint-private': 'E204',
    'host-capability-duplicated': 'E160',
    'host-capability-copied': 'E160',
    'host-capability-rights-private': 'E206',
    'host-capability-stored': 'E144',
    'host-capability-in-array': 'E144',
    'host-capability-in-enum-elements': 'E144',
    'host-main-signature': 'E143',
    'host-test-signature': 'E143',
    'host-export-parameter': 'E325',
    'host-export-result': 'E325',
    'host-io-fields-forged': 'E141',
    'host-stderr-direct': 'E204',
    'host-stream-handle-private': 'E204',
    'host-files-direct': 'E204',
    'host-files-forged': 'E141',
    'host-io-literal-helper': 'E141',
    'host-io-literal-main': 'E141',
    'host-file-open-direct': 'E204',
    'host-file-forged': 'E141',
    'host-file-mint-private': 'E204',
    'host-file-closed-twice': 'E160',
    'host-file-not-closed': 'E331',
    'host-file-try-leaks': 'E331',
    'host-file-fail-leaks': 'E331',
    'host-file-typed-catch-leaks': 'E331',
    'host-file-operand-leaks': 'E331',
    'host-file-match-unbound': 'E331',
    'host-file-deferred-in-branch': 'E331',
    'host-file-in-record': 'E331',
    'host-file-ignored': 'E331',
    'host-file-temporary-field': 'E331',
    'host-file-deferred-moved': 'E160',
    'host-file-deferred-loop': 'E160',
    'host-enum-payload-copied': 'E160',
    'host-write-host-file-removed': 'E204',
    'host-stdin-read-direct': 'E204',
}
STREAMS = ROOT / 'tests/fixtures/host-streams.crk'
DENIED = ROOT / 'tests/exit/host-stream-denied.crk'
BACKENDS = ('interpreter', 'native', 'wasm', 'direct-wasm')
FILES = ROOT / 'tests/fixtures/host-files.crk'
FILES_DENIED = ROOT / 'tests/exit/host-files-denied.crk'
FILE_READ = ROOT / 'tests/fixtures/host-file-read.crk'
FILE_BACKENDS = BACKENDS
# On Windows the two Wasm variants run in the directory addon job.
DIRECTORY_BACKENDS = ('interpreter', 'native') if sys.platform == 'win32' else BACKENDS
READ_ARENA = ROOT / 'tests/fixtures/host-read-arena.crk'
FILE_STREAM = ROOT / 'tests/fixtures/host-file-stream.crk'
STREAM_READ = ROOT / 'tests/fixtures/host-stream-read.crk'
TEST_BLOCK = ROOT / 'tests/fixtures/host-test-block.crk'


class HostCapabilityTests(unittest.TestCase):
    def test_all_backends_agree(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            with self.subTest(backend=backend):
                run = subprocess.run([sys.executable, ROOT / 'crank', 'run', '--backend', backend, FIXTURE],
                                     capture_output=True, timeout=300)
                self.assertEqual(run.returncode, 0, run.stderr.decode())
                self.assertEqual(run.stdout, b'rw 1 0 0 1\nhost io\n')
                self.assertNotIn(b'W140', run.stderr)

    def test_streams_read_and_write_on_all_backends(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                run = subprocess.run([sys.executable, ROOT / 'crank', 'run', '--backend', backend, STREAMS],
                                     input=b'a\x00b', capture_output=True, timeout=300)
                self.assertEqual(run.returncode, 0, run.stderr.decode())
                self.assertEqual(run.stdout, b'a\x00bout\n')
                self.assertTrue(run.stderr.startswith(b'err\n'), run.stderr)

    def test_the_benchmark_host_has_standard_error(self):
        with tempfile.TemporaryDirectory() as folder:
            subprocess.run([sys.executable, ROOT / 'crank', 'build', STREAMS, '--target', 'wasm', '--wasm-backend', 'direct', '-o', folder],
                           check=True, capture_output=True, timeout=300)
            run = subprocess.run(['node', ROOT / 'tools/bench/benchmark_programs_wasm.mjs', Path(folder) / 'module.wasm'],
                                 input=b'a\x00b', capture_output=True, timeout=60)
            record = json.loads(run.stdout)
            self.assertEqual((record['status'], base64.b64decode(record['stdout_base64'])), (0, b'a\x00bout\n'))
            self.assertEqual(run.stderr, b'err\n')

    def test_stdin_streams_in_chunks_on_all_backends(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                run = subprocess.run([sys.executable, ROOT / 'crank', 'run', '--backend', backend, STREAM_READ],
                                     input=b'abcdefg\x00h', capture_output=True, timeout=300)
                self.assertEqual(run.returncode, 1, run.stderr.decode())
                self.assertEqual(run.stdout, b'abcdefg\x00h3\nstream is not readable\n')

    def test_missing_write_right_fails_on_all_backends(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                run = subprocess.run([sys.executable, ROOT / 'crank', 'run', '--backend', backend, DENIED],
                                     capture_output=True, timeout=300)
                self.assertEqual(run.returncode, 1, run.stderr.decode())
                self.assertEqual(run.stdout, b'stream is not writable\n')

    def test_files_write_read_back_and_missing_file(self):
        self.files_write_read_back_and_missing_file(DIRECTORY_BACKENDS)

    def files_write_read_back_and_missing_file(self, backends):
        for backend in backends:
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                target = Path(folder) / 'out.txt'
                run = subprocess.run([sys.executable, ROOT / 'crank', 'run', '--backend', backend, FILES],
                                     input=target.as_posix().encode(), capture_output=True, timeout=300)
                self.assertEqual(run.returncode, 1, run.stderr.decode())
                self.assertEqual(run.stdout, b'hello\nno such file or directory\n')
                self.assertEqual(target.read_bytes(), b'hello\n')

    def test_file_handles_stream_in_chunks_on_all_backends(self):
        self.file_handles_stream_in_chunks_on_all_backends(DIRECTORY_BACKENDS)

    def file_handles_stream_in_chunks_on_all_backends(self, backends):
        # Two writes through one File, then 4-byte reads until 0 (end of file);
        # a File opened for writing refuses to read.
        for backend in backends:
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                target = Path(folder) / 'stream.txt'
                run = subprocess.run([sys.executable, ROOT / 'crank', 'run', '--backend', backend, FILE_STREAM],
                                     input=target.as_posix().encode(), capture_output=True, timeout=300)
                self.assertEqual(run.returncode, 1, run.stderr.decode())
                self.assertEqual(run.stdout, b'hello world\n12 3\nfile is not readable\n')
                self.assertEqual(target.read_bytes(), b'')

    @unittest.skipUnless(sys.platform == 'win32' and os.environ.get('CRANK_NODE_DIR_ADDON'),
                         'needs the Windows Node directory addon')
    def test_windows_wasm_directory_file_operations(self):
        self.files_write_read_back_and_missing_file(('wasm', 'direct-wasm'))
        self.file_handles_stream_in_chunks_on_all_backends(('wasm', 'direct-wasm'))

    def test_file_read_error_matches_on_all_backends(self):
        # POSIX opens a directory for reading; core.fs refuses it on every host.
        for backend in FILE_BACKENDS:
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                run = subprocess.run([sys.executable, ROOT / 'crank', 'run', '--backend', backend, FILE_READ],
                                     input=folder.encode(), capture_output=True, timeout=300)
                self.assertEqual(run.returncode, 1, run.stderr.decode())
                self.assertEqual(run.stdout, b'path is a directory\n')

    def test_reads_land_in_the_arena_without_waste(self):
        # Each read charges 16 header bytes plus the length rounded up to 16,
        # exactly as allocator_reserve would; a read that does not fit fails
        # and gives everything back. An empty file still takes its header.
        for size in (100, 0, 48):
            for backend in FILE_BACKENDS:
                with self.subTest(backend=backend, size=size), tempfile.TemporaryDirectory() as folder:
                    source = Path(folder) / 'in.bin'
                    source.write_bytes(b'x' * size)
                    path = str(source).encode()
                    run = subprocess.run([sys.executable, ROOT / 'crank', 'run', '--backend', backend, READ_ARENA],
                                         input=path, capture_output=True, timeout=300)
                    charge = lambda count: 16 + (count + 15) // 16 * 16
                    fits = charge(size) <= 64
                    expected = f'{charge(len(path))} {len(path)} 3\n{charge(size)} {size}\n'.encode() + b'x' * size
                    expected += f'{size} {charge(size)} 4\n'.encode() if fits else b'0 0 3\n'
                    again = charge(size) * 2 <= 64
                    self.assertEqual(run.stdout, expected + (b'' if again else b'allocation failed\n'))
                    self.assertEqual(run.returncode, 0 if again else 1, run.stderr.decode())

    def test_wasm_host_without_files_reports_unavailable(self):
        # The browser worker passes no io.files; core.fs must say so plainly.
        script = ("import {readFile} from 'node:fs/promises';"
                  "const [runtime, wasm] = process.argv.slice(1);"
                  "const {instantiate} = await import(runtime);"
                  "const input = new TextEncoder().encode('/tmp'); let offset = 0;"
                  "const out = v => { process.stdout.write(v); return 0; };"
                  "const instance = await instantiate(await readFile(wasm), t => process.stdout.write(t), {"
                  "read(t) { const n = Math.min(t.length, input.length - offset);"
                  " t.set(input.subarray(offset, offset + n)); offset += n; return n; },"
                  "write: out, error: out});"
                  "process.exitCode = instance.exports.uni_run();")
        for backend in ('clang', 'direct'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                subprocess.run([sys.executable, ROOT / 'crank', 'build', '--target', 'wasm', '--wasm-backend', backend,
                                '-o', folder, FILE_READ], check=True, capture_output=True, timeout=300)
                run = subprocess.run(['node', '--input-type=module', '-e', script, (ROOT / 'runtime/js/wasm-runtime.mjs').as_uri(),
                                      str(Path(folder) / 'module.wasm')], capture_output=True, timeout=300)
                self.assertEqual(run.returncode, 1, run.stderr.decode())
                self.assertEqual(run.stdout, b'the host gives the program no file access\n')

    def test_windows_node_directory_handle_routing(self):
        # Check the adapter independently of the platform addon job. The Node
        # and addon descriptor tables can contain the same integer.
        script = """
            import assert from 'node:assert/strict';
            import {resolve} from 'node:path';
            process.env.CRANK_NODE_DIR_ADDON = resolve('fake.node');
            Object.defineProperty(process, 'platform', {value: 'win32'});
            const calls = [];
            const listings = [-5, 4097, -10];
            process.dlopen = module => {
                module.exports = {
                    openPath(path, dir) { calls.push(['root', path.toString(), dir]); return 7; },
                    open(dir, path, mode) { calls.push(['open', dir, path.toString(), mode]); return 8; },
                    close(fd) { calls.push(['close', fd]); return 0; },
                    list(fd, data) { assert.equal(fd, 7); return listings.shift(); },
                };
            };
            const {nodeFiles} = await import(process.argv[1]);
            const root = nodeFiles.openPath(Buffer.from('tree'), true);
            const name = Buffer.from('file');
            const child = nodeFiles.openBeneath(root, name, false);
            assert.equal(nodeFiles.openBeneath(7, name, false), -2);
            assert.equal(nodeFiles.openBeneath(-2, name, false), -2);
            assert.equal(nodeFiles.list(root), -5);
            assert.equal(nodeFiles.list(root), -10); // Failure during the larger retry.
            nodeFiles.close(child);
            nodeFiles.close(root);
            nodeFiles.openBeneath(-1, name, false);
            assert.deepEqual(calls, [
                ['root', 'tree', 1], ['open', 7, 'file', 0], ['close', 8],
                ['close', 7], ['open', -1, 'file', 0],
            ]);
        """
        run = subprocess.run(['node', '--input-type=module', '-e', script,
                              (ROOT / 'runtime/js/wasm-node-files.mjs').as_uri()],
                             capture_output=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr.decode())

    def test_node_host_without_directory_support_still_reads_files(self):
        # FreeBSD has neither the Linux descriptor walk nor the Darwin
        # single-name exception. Direct host-path reads still work.
        script = """
            Object.defineProperty(process, 'platform', {value: 'freebsd'});
            const {nodeFiles} = await import(process.argv[1]);
            const path = Buffer.from(process.argv[2]);
            const file = nodeFiles.openPath(path, false);
            if (file < 0) throw new Error(`open failed: ${file}`);
            const bytes = new Uint8Array(3);
            const count = nodeFiles.read(file, bytes);
            const closed = nodeFiles.close(file);
            // Handle -1 is the working directory. Opening an existing file
            // relative to it would succeed on a host with directory support.
            console.log(JSON.stringify([count, [...bytes], closed,
                nodeFiles.openBeneath(-1, Buffer.from('in.bin'), false),
                nodeFiles.create(-1, Buffer.from('new.txt'), 0)]));
        """
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'in.bin'
            source.write_bytes(b'abc')
            run = subprocess.run(['node', '--input-type=module', '-e', script,
                                  (ROOT / 'runtime/js/wasm-node-files.mjs').as_uri(), str(source)],
                                 cwd=folder, capture_output=True, timeout=60)
            self.assertEqual(run.returncode, 0, run.stderr.decode())
            self.assertEqual(json.loads(run.stdout), [3, [97, 98, 99], 0, -2, -2])
            self.assertFalse((Path(folder) / 'new.txt').exists())

    def test_wasm_host_without_directory_support_still_reads_files(self):
        # Exercise the guest's direct file API with the directory-limited adapter,
        # for both emitters even when the tests run on Linux.
        script = """
            import {readFile} from 'node:fs/promises';
            const [runtime, adapter, wasm, path, platform] = process.argv.slice(1);
            delete process.env.CRANK_NODE_DIR_ADDON;
            Object.defineProperty(process, 'platform', {value: platform});
            const {instantiate} = await import(runtime);
            const {nodeFiles} = await import(adapter);
            const input = new TextEncoder().encode(path);
            let offset = 0;
            const out = data => { process.stdout.write(data); return 0; };
            const instance = await instantiate(await readFile(wasm), t => process.stdout.write(t), {
                files: nodeFiles,
                read(data) {
                    const count = Math.min(data.length, input.length - offset);
                    data.set(input.subarray(offset, offset + count));
                    offset += count;
                    return count;
                },
                write: out, error: out,
            });
            process.exitCode = instance.exports.uni_run();
        """
        for backend in ('clang', 'direct'):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                source = Path(folder) / 'in.bin'
                source.write_bytes(b'abc\x00\xff')
                subprocess.run([sys.executable, ROOT / 'crank', 'build', '--target', 'wasm', '--wasm-backend', backend,
                                '-o', folder, FILE_READ], check=True, capture_output=True, timeout=300)
                for platform in ('freebsd', 'darwin'):
                    with self.subTest(platform=platform):
                        run = subprocess.run(['node', '--input-type=module', '-e', script,
                                              (ROOT / 'runtime/js/wasm-runtime.mjs').as_uri(),
                                              (ROOT / 'runtime/js/wasm-node-files.mjs').as_uri(),
                                              str(Path(folder) / 'module.wasm'), str(source), platform],
                                             capture_output=True, timeout=60)
                        self.assertEqual(run.returncode, 0, run.stderr.decode())
                        self.assertEqual(run.stdout, source.read_bytes())

    def test_files_missing_write_right_fails(self):
        for backend in FILE_BACKENDS:
            with self.subTest(backend=backend):
                run = subprocess.run([sys.executable, ROOT / 'crank', 'run', '--backend', backend, FILES_DENIED],
                                     capture_output=True, timeout=300)
                self.assertEqual(run.returncode, 1, run.stderr.decode())
                self.assertEqual(run.stdout, b'file is not writable\n')

    def test_test_blocks_receive_a_host_on_all_backends(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                run = subprocess.run([sys.executable, ROOT / 'crank', 'test', '--backend', backend, TEST_BLOCK],
                                     capture_output=True, timeout=300)
                self.assertEqual(run.returncode, 0, run.stderr.decode())
                self.assertIn(b'printed from a test', run.stdout.splitlines())
                self.assertEqual(run.stdout.count(b'PASS'), 2, run.stdout.decode())

    def test_forging_and_duplication_are_rejected(self):
        for name, code in REJECTED.items():
            with self.subTest(name=name):
                with self.assertRaises(Fault) as caught:
                    checked(ROOT / 'tests/reject' / f'{name}.crk')
                self.assertEqual(caught.exception.diagnostic.code, code)

    def test_io_literal_is_rejected_in_main(self):
        _, _, _, diagnostics = compile_source('fn main() { with IO = IO {} { print(1) } }')
        self.assertEqual([d.code for d in diagnostics], ['E141'])

    def test_prelude_host_needs_no_import(self):
        # Host and stdio are in scope without an import, also in compile_source.
        _, _, checker, diagnostics = compile_source('fn main(host: Host) { with IO = stdio(host) { print(1) } }')
        self.assertEqual(diagnostics, [])
        self.assertEqual(checker.warnings, [])

    def test_root_exports_take_host(self):
        # A root export's leading host: Host is minted by the entry adapter.
        _, checker, diagnostics, _ = compile_path(ROOT / 'tests/pass/io-order.crk')
        self.assertEqual(diagnostics, [])
        _, checker, diagnostics, _ = compile_path(ROOT / 'tests/pass/wasm-host-io.crk')
        self.assertEqual(diagnostics, [])
        run = subprocess.run([sys.executable, ROOT / 'crank', 'run', ROOT / 'tests/pass/io-order.crk'],
                             capture_output=True, timeout=300)
        self.assertEqual(run.returncode, 0, run.stderr.decode())
        self.assertEqual(run.stdout, b'before\nraw\nafter\n')

    def test_io_fields_are_private_to_core_host(self):
        # stdio and context_of fill IO's Stream fields, and nothing else does.
        _, checker, diagnostics, _ = compile_path(FIXTURE)
        self.assertEqual(diagnostics, [])
        literals = []
        def walk(node):
            if node.kind == 'record' and node.value == 'IO': literals.append(node)
            for child in [*expression_children(node), *node.children, *node.attrs.get('body', [])]: walk(child)
        for fn in checker.functions.values(): walk(fn)
        literals = list({id(n): n for n in literals}.values())
        self.assertEqual({Path(n.token.file or '').name for n in literals}, {'host.crk'})
        self.assertEqual([sorted(n.attrs['fields']) for n in literals], [['input', 'output']] * len(literals))
        self.assertIn(len(literals), (1, 2))

    def test_native_units_inline_host_functions(self):
        # Each unit that calls a core.host function holds it as static inline, so
        # Clang folds mint and stdio into main instead of calling another unit.
        from crank_lang.backends.c.backend import CBackend
        from crank_lang.ir.ir import lower
        _, checker, diagnostics, _ = compile_path(FIXTURE)
        self.assertEqual(diagnostics, [])
        backend = CBackend(lower(checker))
        backend.generate()
        self.assertFalse([name for name in backend.native_modules if Path(name).as_posix().endswith('core/host.crk')])
        mint = backend.function_symbols['m1__mint']
        self.assertIn('static inline', next(text for name, text in backend.native_modules.items() if mint in text).split(mint + '(void)\n')[0].rsplit('\n', 1)[-1])

    def test_stdio_binding_has_no_warning(self):
        _, checker, diagnostics, _ = compile_path(FIXTURE)
        self.assertEqual(diagnostics, [])
        self.assertEqual(checker.warnings, [])


if __name__ == '__main__':
    unittest.main()
