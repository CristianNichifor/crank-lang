"""Profiling preserves native provider semantics and target rejection."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.backend import CBackend, build
from crank_lang.backends.c.native_build import COFF, host_target
from crank_lang.tooling.compiler_profile import CompilerProfiler
from crank_lang.ir.ir import lower
from crank_lang.frontend.modules import compile_path

ROOT = Path(__file__).resolve().parents[1]
CLANG = shutil.which('clang')
PROVIDER = r'''
#include "uni_allocator_provider.h"
#include <stdlib.h>
#ifdef _WIN32
#include <malloc.h>
#define aligned_alloc(alignment, bytes) _aligned_malloc(bytes, alignment)
#define free(base) _aligned_free(base)
#endif
static int provider_open(void **state) { *state = NULL; return 0; }
static void *provider_allocate(void *state, size_t bytes, size_t alignment) {
    (void)state; return aligned_alloc(alignment, bytes);
}
static void provider_release(void *state, void *base, size_t bytes, size_t alignment) {
    (void)state; (void)bytes; (void)alignment; free(base);
}
static void provider_close(void *state) { (void)state; }
const uni_allocator_provider_v1 custom_storage = {
    1, sizeof(uni_allocator_provider_v1), provider_open,
    provider_allocate, provider_release, provider_close
};
'''


class ProviderProfileIntegrationTests(unittest.TestCase):
    @unittest.skipUnless(CLANG, 'clang required')
    def test_imported_provider_artifacts_and_cache_are_profile_independent(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / 'storage.crk').write_text(
                'module storage\nexport extern "C" allocator custom_storage;\n')
            source = directory / 'main.crk'
            source.write_text('''import storage.{custom_storage}
            import "base:mem"
            error Error { include mem.Error }
            fn work()->Error!i32 {unsafe {
                mut p=try native_allocator(custom_storage)
                mut bytes=try buffer.reserve(u8,mut p,0)
                try buffer.grow(mut bytes,1)
                try buffer.push(mut bytes,42 as u8)
                return bytes[0] as i32
            }}
            fn main() {
                assert_equal(work() catch -1,42)
                assert_equal(live_allocations(),0)
                print(42)
            }
            ''')
            provider = directory / 'provider.c'
            provider.write_text(PROVIDER)
            foreign_object = directory / 'provider.o'
            subprocess.run([CLANG, '-std=c11', *([] if host_target() == COFF else ['-fPIC']), '-I', str(ROOT / 'runtime/c'),
                            '-c', str(provider), '-o', str(foreign_object)],
                           check=True, capture_output=True, text=True)
            output = directory / 'out'

            def assemble():
                _, checker, diagnostics, _ = compile_path(source)
                self.assertEqual(diagnostics, [])
                ir = lower(checker)
                emitted = CBackend(ir).generate()
                _, manifest = build(ir, output, target='native', native_artifact='exe',
                                    foreign_objects=[foreign_object])
                artifacts = {name: (output / name).read_bytes() for name in (
                    'module.c', 'module.h', 'module.imports.h', 'uni_allocator_provider.h',
                    'module.json', 'module.ir.json', 'module.layouts.json', host_target().program_name)}
                receipt = json.loads((output / 'module.native.json').read_text())
                result = subprocess.run([str(output / host_target().program_name)],
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                return ir.dump(), emitted, manifest, artifacts, receipt['key'], result.stdout

            plain = assemble()
            self.assertEqual(plain[-1], '42\n')
            # Measure counters, not elapsed times: remove the cache to exercise
            # a profiled cold build at precisely the same source/output paths.
            shutil.rmtree(output / '.native-cache')
            with CompilerProfiler() as cold:
                profiled = assemble()
            self.assertEqual(plain, profiled)
            self.assertGreater(cold.counters.get('native_objects_compiled', 0), 0)
            with CompilerProfiler() as warm:
                repeated = assemble()
            self.assertEqual(profiled, repeated)
            self.assertEqual(warm.counters.get('native_objects_compiled', 0), 0)
            self.assertEqual(warm.counters.get('native_objects_reused', 0),
                             cold.counters['native_objects_compiled'])
            phases = {event['phase'] for event in cold.events}
            self.assertTrue({'specialization', 'cleanup verification', 'IR verification',
                             'native objects', 'link'} <= phases)

    def test_unused_generic_native_type_rejection_preserves_failed_cli_profile(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            source = directory / 'main.crk'
            source.write_text('fn helper(comptime T:Type,a:mut NativeAllocator) {} fn main() {}')
            environment = dict(os.environ)
            environment.pop('UNI_COMPILER_PROFILE', None)
            for target in ('wasm', 'both'):
                with self.subTest(target=target):
                    output = directory / target
                    args = [sys.executable, str(ROOT / 'crank'), 'build', str(source),
                            '--target', target, '-o', str(output)]
                    plain = subprocess.run(args, env=environment, capture_output=True,
                                           text=True, timeout=60)
                    destination = directory / (target + '.json')
                    profiled = subprocess.run(args,
                        env=dict(environment, UNI_COMPILER_PROFILE=str(destination)),
                        capture_output=True, text=True, timeout=60)
                    self.assertNotEqual(plain.returncode, 0)
                    self.assertEqual((plain.returncode, plain.stdout, plain.stderr),
                                     (profiled.returncode, profiled.stdout, profiled.stderr))
                    self.assertIn('E212', profiled.stdout + profiled.stderr)
                    self.assertFalse(output.exists())
                    report = json.loads(destination.read_text())
                    self.assertEqual(report['status'], 'failed')
                    self.assertEqual(report['exit_code'], profiled.returncode)
                    self.assertIn('checking', {event['phase'] for event in report['events']})


if __name__ == '__main__':
    unittest.main()
