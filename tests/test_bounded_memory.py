"""Fixed wasm32 memory limits, evidence, and observable allocator exhaustion."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import build as clang_build
from crank_lang.backends.direct_wasm.direct_wasm import build as direct_build
from crank_lang.frontend.frontend import compile_source
from crank_lang.frontend.modules import compile_path
from crank_lang.backends.shared.resource_profile import verify_wasm_memory
from test_wasm_binary import read_uleb, sections
from crank_lang.backends.direct_wasm.wasm_binary import uleb


ROOT = Path(__file__).resolve().parents[1]
PAGE = 65536
SCALAR = 'export extern "C" fn twice(n: i32) -> i32 { return n * 2 }'
CLANG = shutil.which('clang')
NODE = shutil.which('node')
ENGINES = ('direct', 'clang-debug', 'clang-release') if CLANG else ('direct',)

# A second nested allocation in an offered item fails after the first succeeds.
# Keep the already-committed 40 KiB payload live through catch and retry.
PUSH = """import "base:mem"

error Error { include mem.Error }

    type Row { id: i32, prefix: Buffer(u8), data: Buffer(u8) }
    fn add(rows: mut Buffer(Row), n: usize, id: i32) -> Error!void {
        mut heap = system_allocator()
        try buffer.push(mut rows, Row {
            id: id, prefix: try buffer(u8, mut heap, 8), data: try buffer.fill(mut heap, n, id as u8)
        })
        return
    }
    fn oom() -> Error!void { fail Error.OutOfMemory }
    fn work() -> Error!i32 {
        mut heap = system_allocator()
        let data = try buffer.fill(mut heap, 40000, 13 as u8)
        mut rows = try buffer.reserve(Row, mut heap, 2)
        try buffer.push(mut rows, Row {id: 11, prefix: try buffer(u8, mut heap, 8), data: move data})
        let result = add(mut rows, 40000, 19)
        mut recovered = 0
        if result == oom() {
            assert_equal(rows.len, 1)
            assert_equal(live_allocations(), 3)
            try add(mut rows, 4, 23)
            recovered = 100
        } else { try result }
        assert_equal(rows.len, 2)
        assert_equal(rows[0].data[39999], 13)
        assert_equal(rows[1].data[0] as i32, rows[1].id)
        return recovered + rows[1].id
    }
    export extern "C" fn probe() -> i32 {
        let n = work() catch -1
        assert_equal(live_allocations(), 0)
        return n
    }
"""

# Use the engine's memory object directly. Check denial before and after the
# full sequence, which executes on one instance.
RUN = """
const fs = require('node:fs');
const assert = require('node:assert/strict');
const [out, pages, vectors] = process.argv.slice(1);
const binary = fs.readFileSync(out + '/module.wasm');
const manifest = JSON.parse(fs.readFileSync(out + '/module.json'));
const mod = new WebAssembly.Module(binary);
const {exports} = new WebAssembly.Instance(mod, {});
const memory = exports.memory;
for (let i = 0; i < 2; ++i) {
    assert.equal(memory.buffer.byteLength, Number(pages) * 65536);
    assert.throws(() => memory.grow(1), RangeError);
    for (const [name,args,expected] of JSON.parse(vectors))
        assert.equal(String(exports[manifest[name].symbol](...args)), String(expected));
}
"""


class BoundedMemoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()

    def checked(self, source):
        _, _, checker, errors = compile_source(source)
        self.assertEqual(errors, [], '\n'.join(e.message for e in errors))
        return checker

    def build(self, engine, checker, out, **opts):
        if engine == 'direct':
            return direct_build(checker, out, **opts)
        return clang_build(checker, out, target='wasm', optimize=(engine == 'clang-release'), **opts)

    def check_limits(self, out, pages):
        binary = (out / 'module.wasm').read_bytes()
        # Independent decode of the actual memory section, including flags.
        section = sections(binary)[5]
        offset, fields = 0, []
        while offset < len(section):
            value, offset = read_uleb(section, offset)
            fields.append(value)
        self.assertEqual(fields, [1, 1, pages, pages])
        evidence = json.loads((out / 'module.memory.json').read_text())
        self.assertEqual(evidence, {
            'format': 'unified.wasm-memory.v1', 'initial_pages': pages, 'max_pages': pages,
            'initial_bytes': pages * PAGE, 'max_bytes': pages * PAGE,
            'sha256': hashlib.sha256(binary).hexdigest(),
        })

    def run_calls(self, out, pages, vectors):
        if not NODE:
            self.skipTest('Node is required for raw Wasm memory checks')
        result = subprocess.run([NODE, '-e', RUN, out, str(pages), json.dumps(vectors)],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_scalar_memory_both_profiles_and_upper_limit(self):
        checker = self.checked(SCALAR)
        for engine in ENGINES:
            for profile in ('hosted', 'freestanding'):
                out = self.directory / engine
                with self.subTest(engine=engine, profile=profile):
                    for pages in (2, 3, 65536):
                        files, manifest = self.build(engine, checker, out, profile=profile, wasm_memory_pages=pages)
                        self.assertEqual(set(manifest), {'twice'})
                        self.assertIn(out / 'module.memory.json', files)
                        self.assertEqual(out / 'module.profile.json' in files, profile == 'freestanding')
                        self.check_limits(out, pages)
                        if pages < 65536:
                            self.run_calls(out, pages, [('twice', [21], 42)])
                        # The upper-limit module is inspected without reserving
                        # a four-gigabyte instance in the test process.

    def test_live_prefix_after_failed_offer_and_retry(self):
        checker = self.checked(PUSH)
        for engine in ENGINES:
            for pages, expected in [(2, 123), (3, 19)]:
                with self.subTest(engine=engine, pages=pages):
                    out = self.directory / engine
                    self.build(engine, checker, out, wasm_memory_pages=pages)
                    self.run_calls(out, pages, [('probe', [], expected)] * 4)

    def test_fill_reserve_clone_failures_and_large_block_reuse(self):
        _, checker, errors, _ = compile_path(ROOT / 'examples/bounded-memory.crk')
        self.assertFalse(errors)
        for engine in ENGINES:
            with self.subTest(engine=engine):
                out = self.directory / engine
                self.build(engine, checker, out, wasm_memory_pages=2)
                self.check_limits(out, 2)
                self.run_calls(out, 2, [('__run', [], 0), ('arena_probe', [], 7), ('live', [], 0)] * 3)

    def test_api_and_cli_reject_invalid_budget(self):
        src = self.directory / 'main.crk'
        src.write_text(SCALAR)
        checker = self.checked(SCALAR)
        out = self.directory / 'output'

        def cli(*args):
            return subprocess.run([sys.executable, ROOT / 'crank', 'build', src, '-o', out, *args],
                                  capture_output=True, text=True, timeout=30)

        for pages in (-1, 0, 1, 65537, '2', 2.0, False, True):
            for engine in ENGINES:
                with self.subTest(engine=engine, pages=repr(pages)), self.assertRaises(ValueError):
                    self.build(engine, checker, out, wasm_memory_pages=pages)
        for target in ('native', 'both'):
            with self.subTest(target=target), self.assertRaises(ValueError):
                clang_build(checker, out, target=target, wasm_memory_pages=2)
        for args in [('--target', 'native', '--wasm-memory-pages', '2'), ('--wasm-memory-pages', '2'),
                     ('--target', 'wasm', '--wasm-memory-pages', '1'),
                     ('--target', 'wasm', '--wasm-memory-pages', '65537'),
                     ('--target', 'wasm', '--wasm-memory-pages', '2.5')]:
            with self.subTest(args=args):
                run = cli(*args)
                self.assertNotEqual(run.returncode, 0)
                self.assertIn('wasm-memory-pages', run.stderr)
        self.assertFalse(out.exists())
        for backend in ('direct', 'clang') if CLANG else ('direct',):
            run = cli('--target', 'wasm', '--wasm-backend', backend, '--wasm-memory-pages', '3')
            self.assertEqual(run.returncode, 0, run.stderr)
            self.check_limits(out, 3)

    def test_verifier_rejects_wrong_memory_shapes(self):
        def section(kind, data):
            return bytes([kind]) + uleb(len(data)) + data

        def module(memory, imports=b''):
            return b'\x00asm\x01\x00\x00\x00' + (section(2, imports) if imports else b'') + section(5, memory)

        for name, binary in [
            ('absent', module(b'\x00')), ('no max', module(b'\x01\x00\x02')),
            ('wrong min', module(b'\x01\x01\x02\x03')), ('shared', module(b'\x01\x03\x02\x02')),
            ('memory64', module(b'\x01\x05\x02\x02')),
            ('two local memories', module(b'\x02\x01\x02\x02\x01\x02\x02')),
            ('also imported', module(b'\x01\x01\x02\x02', b'\x01\x01m\x01n\x02\x01\x02\x02')),
        ]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                verify_wasm_memory(binary, 2)

    def test_static_data_must_fit_before_publication(self):
        # A hosted print keeps the entire literal in the active data section,
        # even under Clang -O2. The direct pool begins at 65536 and also needs
        # one byte for the newline. Clang has its own linker and stack layout.
        for engine in ENGINES:
            fit, too_large = (PAGE - 1, PAGE) if engine == 'direct' else (60000, PAGE + 1)
            out = self.directory / engine
            with self.subTest(engine=engine):
                def program(size):
                    return self.checked('export extern "C" fn send() { print("' + 'X' * size + '") }')

                files, _ = self.build(engine, program(fit), out, wasm_memory_pages=2)
                self.check_limits(out, 2)
                original = {p: p.read_bytes() for p in files}
                self.assertIn(b'X' * fit, sections(original[out / 'module.wasm'])[11])
                with self.assertRaisesRegex(ValueError, 'static data'):
                    self.build(engine, program(too_large), out, wasm_memory_pages=2)
                for path, data in original.items():
                    self.assertEqual(path.read_bytes(), data, path.name)
                self.build(engine, program(too_large), out, wasm_memory_pages=3)
                self.check_limits(out, 3)
                self.assertIn(b'X' * too_large, sections((out / 'module.wasm').read_bytes())[11])

    @unittest.skipUnless(CLANG, 'Clang required for the combined-target build')
    def test_failed_unbudgeted_combined_build_preserves_verified_directory(self):
        out = self.directory / 'combined'
        self.build('clang-debug', self.checked(SCALAR), out, wasm_memory_pages=2)
        snapshot = lambda: {str(p.relative_to(out)): p.read_bytes() if p.is_file() else None for p in out.rglob('*')}
        original = snapshot()
        run = subprocess.run

        def fail_wasm_link(args, **opts):
            if '--target=wasm32' in args:
                raise subprocess.CalledProcessError(1, args, stderr='failed Wasm link')
            return run(args, **opts)

        with patch('crank_lang.backends.c.compiler_process.run', side_effect=fail_wasm_link):
            with self.assertRaises(subprocess.CalledProcessError):
                clang_build(self.checked('fn main() -> i32 { return 7 }'), out, target='both')
        self.assertEqual(snapshot(), original)
        self.run_calls(out, 2, [('twice', [4], 8)])

    def test_published_bundle_and_sidecars_on_rebuild(self):
        first = self.checked(SCALAR)
        other = self.checked('export extern "C" fn replacement() -> i32 { return 7 }')
        for engine in ENGINES:
            out = self.directory / engine
            verifier = ('crank_lang.backends.direct_wasm.direct_wasm' if engine == 'direct' else 'crank_lang.backends.c.backend') + '.verify_wasm_memory'
            with self.subTest(engine=engine):
                files, _ = self.build(engine, first, out, profile='freestanding', wasm_memory_pages=2)
                original = {p: p.read_bytes() for p in files}
                with patch(verifier, side_effect=ValueError('bad candidate')):
                    with self.assertRaisesRegex(ValueError, 'bad candidate'):
                        self.build(engine, other, out, wasm_memory_pages=3)
                for path, data in original.items():
                    self.assertEqual(path.read_bytes(), data, path.name)
                if engine != 'direct':
                    rejection = subprocess.CalledProcessError(1, ['clang'], stderr='failed link')
                    with patch('crank_lang.backends.c.compiler_process.run', side_effect=rejection):
                        with self.assertRaises(subprocess.CalledProcessError):
                            self.build(engine, other, out)
                    for path, data in original.items():
                        self.assertEqual(path.read_bytes(), data, path.name)
                self.build(engine, other, out, wasm_memory_pages=3)
                self.assertFalse((out / 'module.profile.json').exists())
                self.check_limits(out, 3)
                self.build(engine, first, out, profile='freestanding')
                self.assertTrue((out / 'module.profile.json').exists())
                self.assertFalse((out / 'module.memory.json').exists())
                files, _ = self.build(engine, first, out)
                self.assertFalse((out / 'module.profile.json').exists())
                original_default = {p: p.read_bytes() for p in files}
                self.build(engine, first, out, wasm_memory_pages=None)
                for path, data in original_default.items():
                    self.assertEqual(path.read_bytes(), data, path.name)
