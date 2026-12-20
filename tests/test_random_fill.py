"""Host entropy through the public wrapper on each backend."""
import ctypes
import errno
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import CBackend, build as build_clang
from crank_lang.backends.c.native_build import host_target
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.backends.direct_wasm.wasm_binary import Module
from crank_lang.backends.shared.wasi_target import WASI_MODULE, wasm_imports
from crank_lang.frontend.frontend import compile_source
from crank_lang.frontend.modules import BUNDLED_CORE, ModuleLoader, compile_path
from crank_lang.interpreter.runtime import Cell, Interpreter
from crank_lang.ir.ir import lower
from scripts.check_wasi import wasi_command

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/fixtures/random-fill.crk'
CLANG, NODE = shutil.which('clang'), shutil.which('node')
RUNTIME = ROOT / 'runtime/js/wasm-runtime.mjs'

# Count, scripted provider statuses, expected public status, actual call lengths.
CASES = [
    (0, [], 0, []),
    (1, [0], 0, [1]),
    (65535, [0], 0, [65535]),
    (65536, [0], 0, [65536]),
    (65537, [0, 0], 0, [65536, 1]),
    (131073, [0, -1], -1, [65536, 65536]),
    (1, [-2], -2, [1]),
    (1, [-5], -5, [1]),
    (1, [17], -1, [1]),
]
PATTERN = bytes(i % 251 for i in range(65536))


def checked_fixture():
    _, checker, diagnostics, _ = compile_path(FIXTURE)
    if diagnostics:
        raise AssertionError(diagnostics)
    return checker


def probe_interpreter(vm, count, exact=True):
    fn = vm.checker.functions[vm.checker.exports['fill_probe']]
    params = fn.attrs['params']
    vm.steps = 0
    return vm.invoke(fn, {p.value: Cell(v) for p, v in zip(params, (count, exact), strict=True)})


class InterpreterRandomFillTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ir = lower(checked_fixture())

    def test_exact_bytes_chunking_and_errors(self):
        for count, statuses, result, lengths in CASES:
            with self.subTest(count=count, statuses=statuses):
                calls = []

                def provider(length):
                    status = statuses[len(calls)]
                    calls.append(length)
                    if status == -2:
                        raise NotImplementedError()
                    if status == -5:
                        raise PermissionError(errno.EACCES, 'denied')
                    if status == -1:
                        raise OSError(errno.EIO, 'failed')
                    if status:
                        return b''  # A short host result is a failure.
                    return PATTERN[:length]

                vm = Interpreter(self.ir, limit=10_000_000)
                vm.random_bytes = provider
                self.assertEqual(probe_interpreter(vm, count), result)
                self.assertEqual(calls, lengths)

    def test_unavailable_and_zero_length(self):
        vm = Interpreter(self.ir)
        vm.random_bytes = None
        self.assertEqual(probe_interpreter(vm, 0), 0)
        self.assertEqual(probe_interpreter(vm, 1), -2)

    def test_unsupported_provider(self):
        for cause in {errno.ENOSYS, getattr(errno, 'ENOTSUP', errno.ENOSYS)}:
            vm = Interpreter(self.ir)
            with patch.object(vm, 'random_bytes', side_effect=OSError(cause, 'unsupported')) as provider:
                self.assertEqual(probe_interpreter(vm, 1), -2)
                provider.assert_called_once_with(1)

    def test_real_provider(self):
        vm = Interpreter(self.ir)
        self.assertEqual(vm.run(), None)

    def test_denied_leaf_never_contacts_provider(self):
        # A core-only fixture: public code has no way to mint a denied token.
        loader = ModuleLoader()
        path = BUNDLED_CORE / 'host.crk'
        source = path.read_text(encoding='utf-8')
        self.assertIn('RandomAccess { rights: 1 }', source)
        loader.inline_sources[path] = source.replace('RandomAccess { rights: 1 }',
                                                     'RandomAccess { rights: 0 }', 1)
        _, checker, diagnostics, _ = loader.load(FIXTURE)
        self.assertEqual(diagnostics, [])
        vm = Interpreter(lower(checker))
        with patch.object(vm, 'random_bytes', side_effect=AssertionError('denied provider called')) as provider:
            self.assertEqual(probe_interpreter(vm, 0), -5)
            self.assertEqual(probe_interpreter(vm, 1), -5)
            provider.assert_not_called()


# Replace the native OS provider only for this test build. The bounded C
# wrapper and the public Crank wrapper are the ones from the real build.
MOCK_C = r'''
static uni_u32 random_calls, random_lengths[3];
static int random_status[3];
__attribute__((visibility("default"))) void test_random_reset(int first, int second) {
    random_calls = 0;
    random_status[0] = first;
    random_status[1] = second;
    random_status[2] = -1;
}
__attribute__((visibility("default"))) uni_u32 test_random_calls(void) { return random_calls; }
__attribute__((visibility("default"))) uni_u32 test_random_length(uni_u32 i) { return random_lengths[i]; }
static int uni_random_provider(uni_u8 *data, uni_u32 count) {
    if (random_calls >= 3) return -1;
    random_lengths[random_calls] = count;
    int status = random_status[random_calls++];
    if (status) return status;
    for (uni_u32 i = 0; i < count; ++i) data[i] = (uni_u8)(i % 251);
    return 0;
}
'''


@unittest.skipUnless(CLANG and sys.platform != 'win32', 'Native shared test build requires Clang on Unix')
class NativeRandomFillTests(unittest.TestCase):
    def test_deterministic_provider(self):
        runtime_text = CBackend.runtime_text

        def substitute(backend, name):
            text = runtime_text(backend, name)
            if name == 'c_random_runtime.h':
                wrapper = text.index('static __attribute__((unused)) int uni_random_fill(')
                return MOCK_C + text[wrapper:]
            return text

        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            with patch.object(CBackend, 'runtime_text', substitute):
                _, manifest = build_clang(checked_fixture(), directory, target='native',
                                          native_artifact='shared', optimize=True)
            library = ctypes.CDLL(str(directory / 'module.so'))
            reset = library.test_random_reset
            reset.argtypes, reset.restype = (ctypes.c_int, ctypes.c_int), None
            count = library.test_random_calls
            count.argtypes, count.restype = (), ctypes.c_uint32
            length = library.test_random_length
            length.argtypes, length.restype = (ctypes.c_uint32,), ctypes.c_uint32
            probe = getattr(library, manifest['fill_probe']['symbol'])
            probe.argtypes, probe.restype = (ctypes.c_uint32, ctypes.c_bool), ctypes.c_int32
            for n, statuses, result, lengths in CASES:
                with self.subTest(count=n, statuses=statuses):
                    reset(*(statuses + [-1, -1])[:2])
                    self.assertEqual(probe(n, True), result)
                    self.assertEqual([length(i) for i in range(count())], lengths)


@unittest.skipUnless(CLANG, 'Clang required for native entropy smoke')
class NativeRandomSmokeTests(unittest.TestCase):
    def test_real_provider_debug_and_release(self):
        for optimize in (False, True):
            with self.subTest(optimize=optimize), tempfile.TemporaryDirectory() as temp:
                directory = Path(temp)
                build_clang(checked_fixture(), directory, target='native',
                            native_artifact='exe', optimize=optimize, build_facts=True)
                facts = json.loads((directory / 'build.json').read_text())
                self.assertIn('runtime:c_random_runtime.h', facts['inputs'])
                run = subprocess.run([directory / host_target().program_name],
                                     capture_output=True, timeout=30)
                self.assertEqual(run.returncode, 0, run.stderr)

    @unittest.skipUnless(sys.platform in ('linux', 'darwin'), 'POSIX adapter requires getrandom or getentropy')
    def test_posix_adapter_retries_and_failures(self):
        with tempfile.TemporaryDirectory() as temp:
            executable = Path(temp) / 'random-adapter'
            result = subprocess.run([CLANG, '-std=c11', '-I', ROOT / 'runtime/c',
                                     ROOT / 'tests/fixtures/random-adapter.c', '-o', executable],
                                    capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            result = subprocess.run([executable], capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)


JS_PRELUDE = '''
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
const {instantiate} = await import(process.argv[1]);
const bytes = readFileSync(process.argv[2]);
const cases = JSON.parse(process.argv[3]);
const create = io => instantiate(bytes, () => {}, io);
'''


@unittest.skipUnless(CLANG and NODE, 'Clang and Node required for Wasm entropy checks')
class WasmRandomFillTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.directory = Path(temp.name)
        cls.modules = []
        for name, builder in [('clang', build_clang), ('direct', build_direct)]:
            directory = cls.directory / name
            kwargs = {'target': 'wasm', 'optimize': True} if name == 'clang' else {}
            builder(checked_fixture(), directory, **kwargs)
            cls.modules.append(directory / 'module.wasm')

    def node(self, module, script):
        run = subprocess.run([NODE, '--unhandled-rejections=strict', '--input-type=module',
                              '-e', JS_PRELUDE + script, RUNTIME.as_uri(), str(module), json.dumps(CASES)],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_explicit_provider_and_errors(self):
        for module in self.modules:
            with self.subTest(module=module.parent.name):
                self.assertIn(('env', 'random_fill'), wasm_imports(module.read_bytes()))
                self.node(module, '''
                    for (const [n, statuses, result, lengths] of cases) {
                        const calls = [];
                        const {exports: guest} = await create({randomFill(view) {
                            const status = statuses[calls.length];
                            calls.push(view.length);
                            if (status === 0) {
                                for (let i = 0; i < view.length; ++i) view[i] = i % 251;
                            }
                            return status;
                        }});
                        assert.equal(guest.fill_probe(n, 1), result);
                        assert.deepEqual(calls, lengths);
                    }
                    const absent = (await create({})).exports;
                    assert.equal(absent.fill_probe(0, 1), 0);
                    assert.equal(absent.fill_probe(1, 1), -2);
                    for (const bad of [() => undefined, () => 1.5, () => true,
                                       () => 1n, () => 2 ** 32, () => Promise.resolve(0)]) {
                        const guest = (await create({randomFill: bad})).exports;
                        assert.throws(() => guest.fill_probe(1, 1), TypeError);
                    }
                    let guest;
                    guest = (await create({randomFill() { guest.fill_probe(0, 1); return 0; }})).exports;
                    assert.throws(() => guest.fill_probe(1, 1), WebAssembly.RuntimeError);
                    guest = (await create({randomFill() { guest.memory.grow(1); return 0; }})).exports;
                    assert.throws(() => guest.fill_probe(1, 1), WebAssembly.RuntimeError);
                ''')

    def test_real_node_provider(self):
        for module in self.modules:
            with self.subTest(module=module.parent.name):
                run = subprocess.run([NODE, ROOT / 'runtime/js/wasm-call.mjs', module.parent],
                                     capture_output=True, timeout=30)
                self.assertEqual(run.returncode, 0, run.stderr)

    def test_raw_range_checks_precede_provider(self):
        module = Module()
        index = module.import_function('env', 'random_fill', ('i32', 'i32'), 'i32')
        module.export_function('raw_fill', index)
        module.declare_memory(2, 3, export='memory')
        filename = self.directory / 'raw.wasm'
        filename.write_bytes(module.encode())
        self.node(filename, '''
            let calls = 0;
            const guest = (await create({randomFill(view) { calls++; view.fill(42); return 0; }})).exports;
            for (const [ptr, len] of [[0, 65537], [131072, 1], [131071, 2], [-1, 1], [0, -1]]) {
                assert.throws(() => guest.raw_fill(ptr, len), WebAssembly.RuntimeError);
            }
            assert.equal(calls, 0);
            assert.equal(guest.raw_fill(1, 65536), 0);
            assert.equal(calls, 1);
            const memory = new Uint8Array(guest.memory.buffer);
            assert.equal(memory[0], 0);
            assert.equal(memory[1], 42);
            assert.equal(memory[65536], 42);
            assert.equal(memory[65537], 0);
        ''')

    def test_wasi_imports_and_actual_provider(self):
        for name, builder in [('clang', build_clang), ('direct', build_direct)]:
            with self.subTest(backend=name):
                directory = self.directory / (name + '-wasi')
                kwargs = {'target': 'wasm', 'optimize': True} if name == 'clang' else {}
                builder(checked_fixture(), directory, wasi=True, **kwargs)
                module = directory / 'module.wasm'
                imports = wasm_imports(module.read_bytes())
                self.assertIn((WASI_MODULE, 'random_get'), imports)
                self.assertEqual({namespace for namespace, _ in imports}, {WASI_MODULE})
                run = subprocess.run([NODE, ROOT / 'tools/wasi-run.mjs', module],
                                     capture_output=True, timeout=30)
                self.assertEqual(run.returncode, 0, run.stderr)
                command = wasi_command(module)
                if Path(command[0]).name != 'node':
                    run = subprocess.run(command, capture_output=True, timeout=30)
                    self.assertEqual(run.returncode, 0, run.stderr)
                self.node(module, '''
                    const compiled = new WebAssembly.Module(bytes);
                    const imports = Object.fromEntries(WebAssembly.Module.imports(compiled).map(
                        ({name}) => [name, () => { throw Error(`Unexpected WASI call ${name}`); }]));
                    const statuses = new Map([[0, 0], [-5, 76], [-2, 52], [-1, 29], [17, 15]]);
                    for (const [n, answers, result, lengths] of cases) {
                        const calls = [];
                        let guest;
                        imports.random_get = (ptr, length) => {
                            const status = answers[calls.length];
                            calls.push(length);
                            if (status === 0) {
                                const view = new Uint8Array(guest.memory.buffer, ptr >>> 0, length >>> 0);
                                for (let i = 0; i < view.length; ++i) view[i] = i % 251;
                            }
                            return statuses.get(status);
                        };
                        guest = new WebAssembly.Instance(compiled, {wasi_snapshot_preview1: imports}).exports;
                        assert.equal(guest.fill_probe(n, 1), result);
                        assert.deepEqual(calls, lengths);
                    }
                    for (const [errno, result] of [[2, -5], [63, -5], [58, -2]]) {
                        imports.random_get = () => errno;
                        const guest = new WebAssembly.Instance(compiled, {wasi_snapshot_preview1: imports}).exports;
                        assert.equal(guest.fill_probe(1, 1), result);
                    }
                ''')

    def test_unused_provider_is_not_emitted(self):
        source = '''import "core:random"
fn main(host: Host) { mut rng = random.from_seed(7) print(random.next_u64(mut rng)) }
'''
        _, _, checker, diagnostics = compile_source(source)
        self.assertEqual(diagnostics, [])
        for name, builder in [('clang', build_clang), ('direct', build_direct)]:
            with self.subTest(backend=name):
                directory = self.directory / (name + '-unused')
                kwargs = {'target': 'wasm', 'optimize': True} if name == 'clang' else {}
                builder(checker, directory, **kwargs)
                binary = (directory / 'module.wasm').read_bytes()
                self.assertNotIn(('env', 'random_fill'), wasm_imports(binary))
        directory = self.directory / 'native-unused'
        build_clang(checker, directory, target='native', emit='c')
        self.assertFalse('uni_random_fill' in (directory / 'module.c').read_text(),
                         'Seeded-only emitted C includes host entropy')
        build_clang(checker, directory, target='native', native_artifact='exe',
                    optimize=True, build_facts=True)
        facts = json.loads((directory / 'build.json').read_text())
        self.assertNotIn('runtime:c_random_runtime.h', facts['inputs'])


if __name__ == '__main__':
    unittest.main()
