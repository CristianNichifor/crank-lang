"""Exercise the file-to-stream bridge against WASI and a counted resource provider."""
from contextlib import contextmanager
import importlib.util
from pathlib import Path
import shutil
import tempfile
import unittest

from crank_lang.tooling.wasm_held_streams import HeldFilter, Progress, _call, build_filter
from crank_lang.tooling.wasm_preopen_streams import FileStreamError, preopened_streams


FILTER = Path(__file__).parent / 'fixtures/wasi-stream-filter.crk'
GRANTS = dict(input_dir='source', input_name='bytes', output_dir='target', output_name='result')


@unittest.skipUnless(importlib.util.find_spec('wasmtime'), 'needs Wasmtime Python bindings')
class PreopenTests(unittest.TestCase):
    @contextmanager
    def filesystem(self, *, writable=True, duplicate=False):
        import wasmtime
        from wasmtime import component

        engine = wasmtime.Engine()
        linker = component.Linker(engine)
        linker.add_wasip2()
        with tempfile.TemporaryDirectory() as root, wasmtime.Store(engine) as store:
            src, dst = Path(root) / 'in', Path(root) / 'out'
            src.mkdir()
            dst.mkdir()
            config = wasmtime.WasiConfig()
            config.preopen_dir(str(dst), 'target', writable)
            config.preopen_dir(str(src), 'source', False)
            if duplicate:
                config.preopen_dir(str(dst), 'source', False)
            store.set_wasi(config)
            yield (engine, linker, store), src, dst

    def test_file_filter_both_backends(self):
        for backend in ('direct', 'clang'):
            if backend == 'clang' and not shutil.which('clang'):
                continue
            with self.subTest(backend=backend), self.filesystem() as (host, src, dst):
                binary = build_filter(FILTER, backend=backend)
                adapter = HeldFilter(*host, binary)
                data = bytes(range(256)) * 16 + b'abc'
                (src / 'bytes').write_bytes(data)
                with preopened_streams(*host, **GRANTS) as pair:
                    self.assertEqual(adapter.transfer(*pair, 4096, 5000, frames=2),
                                     Progress(len(data), len(data), 'eof'))
                    self.assertEqual(adapter.transfer(*pair, 1, 5000), Progress(0, 0, 'eof'))
                self.assertEqual((dst / 'result').read_bytes(), data.upper())
                self.assertEqual((src / 'bytes').read_bytes(), data)

    def test_cancel_before_read_leaves_empty_output(self):
        import wasmtime
        from wasmtime import component

        clock = FILTER.with_name('wasi-pollable-source.wat').read_text(encoding='utf-8')
        with self.filesystem() as (host, src, dst):
            engine, linker, store = host
            adapter = HeldFilter(*host, build_filter(FILTER, cancellable=True))
            (src / 'bytes').write_bytes(b'abc')
            instance = linker.instantiate(store, component.Component(engine, wasmtime.wat2wasm(clock)))
            cancel = _call(store, instance, 'signalled')
            try:
                with preopened_streams(*host, **GRANTS) as pair:
                    self.assertEqual(adapter.transfer(*pair, 3, 5000, cancel=cancel), Progress(0, 0, 'cancelled'))
            finally:
                cancel.drop(store)
            self.assertEqual((dst / 'result').read_bytes(), b'')

    def test_reject_invalid_names_and_ambiguous_or_missing_grants(self):
        with self.filesystem(duplicate=True) as (host, src, dst):
            (src / 'bytes').write_bytes(b'abc')
            for name in ('', '.', '..', '../out', '/abs', 'a\\b', 'C:x', 'a\0b', 'x' * 65529):
                with self.subTest(name=name[:10]), self.assertRaisesRegex(ValueError, 'filename'):
                    with preopened_streams(*host, **dict(GRANTS, output_name=name)):
                        self.fail('unexpected output')
            for label in ('source', 'missing'):
                with self.subTest(label=label), self.assertRaisesRegex(ValueError, 'exactly one'):
                    with preopened_streams(*host, **dict(GRANTS, input_dir=label)):
                        self.fail('unexpected input')
            self.assertEqual(list(dst.iterdir()), [])

    def test_filesystem_failure_does_not_replace_existing_output(self):
        with self.filesystem() as (host, src, dst):
            with self.assertRaises(FileStreamError) as failure:
                with preopened_streams(*host, **GRANTS):
                    self.fail('unexpected input')
            self.assertEqual(failure.exception.code, 'no-entry')
            self.assertFalse((dst / 'result').exists())
            (src / 'bytes').write_bytes(b'abc')
            (dst / 'result').write_bytes(b'keep')
            with self.assertRaises(FileStreamError) as failure:
                with preopened_streams(*host, **GRANTS):
                    self.fail('unexpected replacement')
            self.assertEqual(failure.exception.code, 'exist')
            self.assertEqual((dst / 'result').read_bytes(), b'keep')

    def test_trap_with_live_borrow_does_not_mask_the_original_failure(self):
        import wasmtime
        from wasmtime import component

        # Trap with a handle still in the guest table. Explicit cleanup
        # can fail here and must leave the store to reclaim the resource.
        trap = """(component
          (import "wasi:io/streams@0.2.3" (instance $streams
            (export "input-stream" (type (sub resource)))))
          (alias export $streams "input-stream" (type $input))
          (core module $guest (func (export "fail") (param i32) unreachable))
          (core instance $app (instantiate $guest))
          (func (export "fail") (param "stream" (borrow $input))
            (canon lift (core func $app "fail"))))"""
        with self.filesystem() as (host, src, dst):
            engine, linker, store = host
            instance = linker.instantiate(store, component.Component(engine, wasmtime.wat2wasm(trap)))
            (src / 'bytes').write_bytes(b'abc')
            with self.assertRaisesRegex((wasmtime.Trap, wasmtime.WasmtimeError), 'unreachable'):
                with preopened_streams(*host, **GRANTS) as (reader, _):
                    _call(store, instance, 'fail', reader)
            self.assertEqual((dst / 'result').read_bytes(), b'')

    def test_final_symlink_is_not_followed(self):
        with self.filesystem() as (host, src, dst):
            (src / 'other').write_bytes(b'abc')
            try:
                (src / 'bytes').symlink_to('other')
            except (OSError, NotImplementedError):
                self.skipTest('cannot create a symlink on this host')
            with self.assertRaises(FileStreamError):
                with preopened_streams(*host, **GRANTS):
                    self.fail('unexpected symlink traversal')
            self.assertFalse((dst / 'result').exists())

    def test_directory_input_does_not_create_output(self):
        with self.filesystem() as (host, src, dst):
            (src / 'bytes').mkdir()
            with self.assertRaises((FileStreamError, ValueError)) as failure:
                with preopened_streams(*host, **GRANTS):
                    self.fail('unexpected directory stream')
            self.assertRegex(str(failure.exception), 'directory')
            self.assertFalse((dst / 'result').exists())

    def test_read_only_output_grant(self):
        with self.filesystem(writable=False) as (host, src, dst):
            (src / 'bytes').write_bytes(b'abc')
            with self.assertRaises(FileStreamError) as failure:
                with preopened_streams(*host, **GRANTS):
                    self.fail('unexpected output')
            self.assertIn(failure.exception.code, ('access', 'not-permitted', 'read-only'))
            self.assertFalse((dst / 'result').exists())

    def test_drop_every_owner_once_even_after_partial_setup(self):
        import wasmtime
        from wasmtime import component

        engine = wasmtime.Engine()
        linker = component.Linker(engine)
        descriptor, reader, writer = 70, 71, 72
        dropped = []

        def drop(store, rep):
            dropped.append(rep)

        def directories(store):
            return [(component.ResourceHost.own(i, descriptor), label)
                    for i, label in enumerate(('source', 'target', 'unused'), 1)]

        def owner(rep, kind):
            if rep == failed:
                return 'io'
            return component.ResourceHost.own(rep, kind)

        def open_at(store, directory, paths, name, flags, rights):
            self.assertFalse(directory.owned)
            self.assertEqual(paths, set())
            if directory.to_host(store).rep == 1:
                self.assertEqual((name, flags, rights), ('bytes', set(), {'read'}))
                return owner(4, descriptor)
            self.assertEqual((name, flags, rights), ('result', {'create', 'exclusive'}, {'write'}))
            return owner(6, descriptor)

        def kind(store, file):
            self.assertFalse(file.owned)
            self.assertEqual(file.to_host(store).rep, 4)
            return component.Variant('ok', 'regular-file')

        def read(store, file, offset):
            self.assertFalse(file.owned)
            self.assertEqual((file.to_host(store).rep, offset), (4, 0))
            return owner(5, reader)

        def write(store, file, offset):
            self.assertFalse(file.owned)
            self.assertEqual((file.to_host(store).rep, offset), (6, 0))
            return owner(7, writer)

        with linker.root() as root:
            with root.add_instance('wasi:io/streams@0.2.3') as streams:
                streams.add_resource('input-stream', component.ResourceType.host(reader), drop)
                streams.add_resource('output-stream', component.ResourceType.host(writer), drop)
            with root.add_instance('wasi:filesystem/types@0.2.3') as fs:
                fs.add_resource('descriptor', component.ResourceType.host(descriptor), drop)
                fs.add_func('[method]descriptor.open-at', open_at)
                fs.add_func('[method]descriptor.get-type', kind)
                fs.add_func('[method]descriptor.read-via-stream', read)
                fs.add_func('[method]descriptor.write-via-stream', write)
            with root.add_instance('wasi:filesystem/preopens@0.2.3') as preopens:
                preopens.add_func('get-directories', directories)

        for failed in range(4, 9):
            with self.subTest(failed=failed), wasmtime.Store(engine) as store:
                dropped.clear()
                if failed == 8:
                    with self.assertRaisesRegex(RuntimeError, 'consumer'):
                        with preopened_streams(engine, linker, store, **GRANTS):
                            self.assertEqual(dropped, [])
                            raise RuntimeError('consumer')
                else:
                    with self.assertRaises(FileStreamError) as failure:
                        with preopened_streams(engine, linker, store, **GRANTS):
                            self.fail('unexpected success')
                    self.assertEqual(failure.exception.code, 'io')
                self.assertEqual(dropped, list(range(failed - 1, 0, -1)))
