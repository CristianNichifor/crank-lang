"""Dependency identity never authorizes reuse of checked mutable compiler state."""
from dataclasses import FrozenInstanceError, replace
from hashlib import sha256
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Fault
from crank_lang.ir.ir import lower
from crank_lang.frontend.modules import ModuleLoader, ParseCache
from crank_lang.incremental import semantic_dependencies as dependencies
from crank_lang.incremental.semantic_dependencies import capture_manifest, DependencyChanged


def handle_status(path, fstat=os.fstat):
    """Status as the digest cache sees it: fstat of an open handle, unpatched."""
    with open(path, 'rb') as stream:
        return fstat(stream.fileno())


class DependencyManifestTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        # Compare with the canonical path recorded by the loader even when
        # Windows supplies an 8.3 alias for the temporary directory.
        self.root = Path(temporary.name).resolve()
        self.cache = ParseCache()

    def write(self, name, source):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
        return path

    def capture(self, path):
        return capture_manifest(path, parse_cache=self.cache)

    def test_locate_each_spelling_once_per_manifest_key(self):
        def manifest(folder):
            entry = str(self.root / "main.crk")
            provider = str(folder / "price.crk")
            source = dependencies.SourceIdentity(provider, "raw", "text")
            edges = tuple(dependencies.ImportIdentity(entry, provider, provider, i, i + 1, 1, i + 1)
                          for i in range(64))
            probe = dependencies.ResolutionProbe(provider, True)
            return dependencies.DependencyManifest(entry, entry, (source,), edges, (probe,), None,
                                                   collections=(("tariff", str(folder)),))

        original, moved = manifest(self.root / "old"), manifest(self.root / "new")
        with patch.object(dependencies, "_locate", wraps=dependencies._locate) as locate:
            first = original.key
            self.assertEqual(locate.call_count, 2)
            self.assertEqual(moved.key, first)
            self.assertEqual(locate.call_count, 4)
        self.assertNotEqual(first, replace(original, imports=original.imports[:-1]).key)
        self.assertNotEqual(first, replace(original, collections=moved.collections).key)

    def program(self):
        library = self.write('lib.crk', 'export fn value()->i32{return 1}')
        entry = self.write('main.crk', 'import lib.{value}\nfn main()->i32{return value()}')
        return entry, library

    def test_ordered_sources_edges_and_spans_are_deterministic(self):
        entry, library = self.program()
        first = self.capture(entry)
        self.assertEqual(self.capture(entry), first)
        self.assertEqual(first.revalidate(parse_cache=self.cache).key, first.key)
        self.assertEqual([source.path for source in first.sources], [str(entry), str(library)])
        edge, = first.imports
        self.assertEqual((edge.importer, edge.requested_path, edge.resolved_path),
                         (str(entry), str(library), str(library)))
        self.assertEqual((edge.start, edge.end, edge.line, edge.column), (0, 6, 1, 1))
        self.assertGreater(self.cache.hits, 0)

    def test_same_size_same_mtime_dependency_edit_changes_identity(self):
        entry, library = self.program()
        before = self.capture(entry)
        previous = library.stat()
        library.write_text('export fn value()->i32{return 2}')
        os.utime(library, ns=(previous.st_atime_ns, previous.st_mtime_ns))
        self.assertNotEqual(self.capture(entry).key, before.key)
        with self.assertRaises(DependencyChanged):
            before.revalidate(parse_cache=self.cache)

    def test_private_body_and_unused_declarations_are_dependencies(self):
        entry, library = self.program()
        before = self.capture(entry)
        library.write_text(library.read_text()+'\nfn private_helper()->i32{return 7}')
        after = self.capture(entry)
        self.assertNotEqual(before.key, after.key)
        library.write_text(library.read_text().replace('return 7', 'return true'))
        with self.assertRaises(Fault):
            self.capture(entry)

    def test_import_order_and_each_edge_are_recorded(self):
        self.write('a.crk', 'export fn a(){}')
        self.write('b.crk', 'export fn b(){}')
        entry = self.write('main.crk', 'import a.{a}\nimport b.{b}\nfn main(){a() b()}')
        before = self.capture(entry)
        entry.write_text('import b.{b}\nimport a.{a}\nfn main(){a() b()}')
        after = self.capture(entry)
        self.assertNotEqual(before.key, after.key)
        self.assertEqual([Path(edge.resolved_path).name for edge in after.imports], ['b.crk', 'a.crk'])

    def test_missing_import_privacy_and_cycles_still_fail_when_warm(self):
        entry, library = self.program()
        manifest = self.capture(entry)
        library.unlink()
        with self.assertRaises(Fault) as caught:
            manifest.revalidate(parse_cache=self.cache)
        self.assertEqual(caught.exception.diagnostic.code, 'E202')
        library.write_text('fn value()->i32{return 1}')
        with self.assertRaises(Fault) as caught:
            self.capture(entry)
        self.assertEqual(caught.exception.diagnostic.code, 'E204')
        entry.write_text('import lib.{value}\nexport fn main()->i32{return value()}')
        library.write_text('import main.{main}\nexport fn value()->i32{return main()}')
        with self.assertRaises(Fault) as caught:
            self.capture(entry)
        self.assertEqual(caught.exception.diagnostic.code, 'E201')

    def test_resolution_probes_are_ordered_frozen_and_detached(self):
        self.write('shared.crk', 'export fn value()->i32{return 1}')
        library = self.write('nested/lib.crk', 'import other.{other}\nexport fn second()->i32{return other()}')
        other = self.write('nested/other.crk', 'export fn other()->i32{return 2}')
        entry = self.write('main.crk', 'import shared.{value}\nimport nested.lib.{second}\nfn main(){}')
        manifest = self.capture(entry)
        expected = [(str(path.with_suffix(suffix)), suffix == '.crk') for path in (self.root / 'shared.crk', library, other)
                    for suffix in ('.crk', '.native.crk', '.wasm.crk')]
        self.assertEqual([(probe.path, probe.is_file) for probe in manifest.resolution_probes], expected)
        self.assertEqual(manifest.format, 'unified.semantic-dependencies.v2')
        self.assertEqual(manifest.revalidate(parse_cache=self.cache), manifest)
        with self.assertRaises(FrozenInstanceError):
            manifest.resolution_probes[0].is_file = False
        detached = manifest.to_dict()
        detached['resolution_probes'][0]['is_file'] = False
        self.assertTrue(manifest.resolution_probes[0].is_file)

    def test_non_core_resolution_still_uses_only_local_target(self):
        entry, library = self.program()
        plain = ModuleLoader()
        self.assertEqual(plain.resolve_import(entry, 'lib'), library)
        missing = plain.resolve_import(entry, 'missing.library')
        self.assertEqual(missing, self.root / 'missing/library.crk')
        entry.write_text('import missing.library.{value}\nfn main(){}')
        with self.assertRaises(Fault) as caught:
            self.capture(entry)
        self.assertEqual(caught.exception.diagnostic.code, 'E202')

    def test_equal_source_paths_and_symlink_targets_remain_distinct(self):
        a = self.write('a.crk', 'fn main(){}')
        b = self.write('b.crk', 'fn main(){}')
        self.assertNotEqual(self.capture(a).key, self.capture(b).key)
        link = self.root / 'entry.crk'
        link.symlink_to(a)
        before = self.capture(link)
        link.unlink()
        link.symlink_to(b)
        self.assertNotEqual(before.key, self.capture(link).key)

    def test_raw_newline_content_is_distinct_while_spans_use_decoded_text(self):
        self.write('lib.crk', 'export fn value()->i32{return 1}')
        entry = self.root / 'main.crk'
        lf = b'// note\nimport lib.{value}\nfn main()->i32{return value()}\n'
        crlf = lf.replace(b'\n', b'\r\n')
        entry.write_bytes(lf)
        before = self.capture(entry)
        entry.write_bytes(crlf)
        after = self.capture(entry)
        for manifest, raw in ((before, lf), (after, crlf)):
            self.assertEqual(manifest.sources[0].bytes_sha256, sha256(raw).hexdigest())
            self.assertEqual(manifest.sources[0].text_sha256, sha256(lf).hexdigest())
            edge, = manifest.imports
            self.assertEqual((edge.start, edge.end, edge.line, edge.column), (8, 14, 2, 1))
        self.assertEqual(before.sources[0].text_sha256, after.sources[0].text_sha256)
        self.assertNotEqual(before.sources[0].bytes_sha256, after.sources[0].bytes_sha256)
        self.assertNotEqual(before.key, after.key)

    def test_manifest_and_serialization_do_not_share_mutable_state(self):
        entry, _ = self.program()
        manifest = self.capture(entry)
        original = manifest.key
        with self.assertRaises(FrozenInstanceError):
            manifest.entry_path = 'changed'
        with self.assertRaises(FrozenInstanceError):
            manifest.sources[0].path = 'changed'
        copy = manifest.to_dict()
        copy['sources'][0]['path'] = 'changed'
        copy['compiler']['sources'] = ()
        self.assertEqual(manifest.key, original)
        self.assertEqual(self.capture(entry), manifest)

    def test_every_capture_runs_lowering_and_lifetime_checks(self):
        entry = self.write('main.crk', 'fn main(){}')
        from crank_lang.semantics import ownership
        from crank_lang.semantics import origins
        with patch('crank_lang.incremental.semantic_dependencies.lower', wraps=lower) as lowering, \
             patch('crank_lang.semantics.ownership.check_ownership', wraps=ownership.check_ownership) as ownership_check, \
             patch('crank_lang.semantics.origins.analyze_origins', wraps=origins.analyze_origins) as origins_check:
            self.capture(entry)
            self.capture(entry)
        self.assertEqual((lowering.call_count, ownership_check.call_count, origins_check.call_count), (2, 2, 2))

    def test_generic_concrete_failure_and_ownership_failure_produce_no_manifest(self):
        entry = self.write('main.crk', 'fn mod(comptime T:Type,a:T,b:T)->T{return a%b}\n'
                           'fn main()->i32{return mod(i32,7,3)}')
        self.capture(entry)
        entry.write_text(entry.read_text().replace('->i32{return mod(i32,7,3)}',
                                                  '->f64{return mod(f64,7.0,3.0)}'))
        with self.assertRaises(Fault):
            self.capture(entry)
        entry.write_text('import "base:mem"\n\nerror Error { include mem.Error }\n\nfn consume(b:Buffer(u8)){} fn main()->Error!void {'
                         'mut heap=system_allocator() let b=try buffer(u8,mut heap,1) consume(move b) consume(move b) return}')
        with self.assertRaises(Fault):
            self.capture(entry)
        entry.write_text('fn main(){}')
        self.capture(entry)

    def test_source_mutation_during_lowering_cannot_publish_identity(self):
        entry, library = self.program()
        def mutate(checker):
            result = lower(checker)
            library.write_text('export fn value()->i32{return 2}')
            return result
        with patch('crank_lang.incremental.semantic_dependencies.lower', side_effect=mutate):
            with self.assertRaises(DependencyChanged):
                self.capture(entry)

    def test_compiler_identity_change_is_part_of_key_and_checked_during_capture(self):
        entry = self.write('main.crk', 'fn main(){}')
        before = self.capture(entry)
        changed = replace(before.compiler, python_version='different compiler runtime')
        with patch('crank_lang.incremental.semantic_dependencies._compiler_identity', return_value=changed):
            after = self.capture(entry)
        self.assertNotEqual(before.key, after.key)
        with patch('crank_lang.incremental.semantic_dependencies._compiler_identity', side_effect=[before.compiler, changed]):
            with self.assertRaises(DependencyChanged):
                self.capture(entry)

    @staticmethod
    def sources_by_path(root):
        """What _compiler_sources returns, by the plain definition."""
        return tuple((path.relative_to(root).as_posix(), sha256(path.read_bytes()).hexdigest())
                     for path in sorted((root / 'crank_lang').rglob('*.py')))

    def test_compiler_sources_are_those_of_a_plain_recursive_listing(self):
        self.assertEqual(dependencies._compiler_sources(), self.sources_by_path(dependencies.ROOT))
        root = self.root / 'compiler'
        for name in ('a.py', 'a-b.py', 'a/b.py', 'a/c/d.py', 'B.py', 'a.b/c.py', '.hidden.py', '.kept/x.py', 'é.py',
                     'notes.txt', 'a.pyc', '__pycache__/a.py', 'empty/none.txt'):
            path = root / 'crank_lang' / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(name)
        with patch.object(dependencies, 'ROOT', root):
            found = dependencies._compiler_sources()
            self.assertEqual(found, self.sources_by_path(root))
            self.assertEqual(len(found), 10)
            # Control: the order is that of the path components, not of the spelled paths.
            self.assertNotEqual(found, tuple(sorted(found)))

    @unittest.skipUnless(hasattr(os, 'symlink') and os.name == 'posix', 'needs symbolic links')
    def test_compiler_sources_read_linked_files_and_skip_linked_folders(self):
        root, outside = self.root / 'compiler', self.root / 'outside'
        (root / 'crank_lang').mkdir(parents=True)
        outside.mkdir()
        (outside / 'far.py').write_text('far')
        (root / 'crank_lang/near.py').symlink_to(outside / 'far.py')
        (root / 'crank_lang/folder').symlink_to(outside, target_is_directory=True)
        with patch.object(dependencies, 'ROOT', root):
            found = dependencies._compiler_sources()
            self.assertEqual(found, self.sources_by_path(root))
            self.assertEqual([name for name, _ in found], ['crank_lang/near.py'])
            # A folder with the name of a source is refused, as it was.
            (root / 'crank_lang/odd.py').mkdir()
            with self.assertRaises(OSError):
                dependencies._compiler_sources()

    def test_compiler_sources_see_edits_that_keep_size_and_times(self):
        root = self.root / 'compiler'
        (root / 'crank_lang/ir').mkdir(parents=True)
        source = root / 'crank_lang/ir/ir.py'
        source.write_text('limit = 1')
        with patch.object(dependencies, 'ROOT', root):
            before = dependencies._compiler_sources()
            pins = {before[0][0]: (source.read_bytes(), before[0][1])}
            with patch.object(dependencies, '_digest', wraps=dependencies._digest) as digest:
                self.assertEqual(before, dependencies._compiler_sources(pins))
                digest.assert_not_called()
            status = source.stat()
            source.write_text('limit = 2')
            os.utime(source, ns=(status.st_atime_ns, status.st_mtime_ns))
            self.assertEqual((source.stat().st_size, source.stat().st_mtime_ns), (status.st_size, status.st_mtime_ns))
            edited = dependencies._compiler_sources()
            self.assertNotEqual(before, edited)
            with patch.object(dependencies, '_digest', wraps=dependencies._digest) as digest:
                self.assertEqual(edited, dependencies._compiler_sources(pins))
                digest.assert_called_once_with(source.read_bytes())
            (root / 'crank_lang/new.py').write_text('')
            self.assertEqual(dependencies._compiler_sources(pins), self.sources_by_path(root))
            self.assertNotEqual(edited, dependencies._compiler_sources())
            (root / 'crank_lang/new.py').unlink()
            source.write_text('limit = 1')
            self.assertEqual(before, dependencies._compiler_sources())

    def test_compiler_executable_digest_matches_full_content_hash(self):
        executable = Path(sys.executable).resolve(strict=True)
        for strict in (True, False):
            with self.subTest(strict=strict), \
                 patch('crank_lang.incremental.semantic_dependencies.sys.executable', str(executable)):
                identity = dependencies._compiler_identity(verify_executable_hash=strict)
        self.assertEqual(identity.executable, str(executable))
        self.assertEqual(identity.executable_sha256,
                         sha256(executable.read_bytes()).hexdigest())

    def test_compiler_executable_digest_rehashes_mutation_across_buffers(self):
        executable = self.root / 'python-image'
        executable.write_bytes(b'a' * 600_000)
        original_stat = executable.stat()
        with patch('crank_lang.incremental.semantic_dependencies.sys.executable', str(executable)):
            before = dependencies._compiler_identity(verify_executable_hash=True)
            with executable.open('r+b') as stream:
                stream.seek(262_144 + 37)
                stream.write(b'b')
            os.utime(executable, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
            after = dependencies._compiler_identity(verify_executable_hash=True)
        self.assertEqual(before.executable, after.executable)
        self.assertEqual(executable.stat().st_size, original_stat.st_size)
        self.assertEqual(executable.stat().st_mtime_ns, original_stat.st_mtime_ns)
        self.assertNotEqual(before.executable_sha256, after.executable_sha256)
        self.assertEqual(after.executable_sha256,
                         sha256(executable.read_bytes()).hexdigest())

    def executable_image(self):
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop(dependencies.STRICT_REHASH_ENV, None)
        executable = self.root / 'python-image'
        executable.write_bytes(b'interpreter image')
        previous = dependencies._EXECUTABLE_DIGEST
        dependencies._EXECUTABLE_DIGEST = None
        self.addCleanup(setattr, dependencies, '_EXECUTABLE_DIGEST', previous)
        return executable

    def hashes(self, executable, *, now=None, strict=False):
        """Return (executable digests, full hashes) for one identity check."""
        if now is None:
            status = handle_status(Path(executable).resolve())
            now = max(status.st_mtime_ns, status.st_ctime_ns) + dependencies._SETTLED_NS + 1_000
        with patch('crank_lang.incremental.semantic_dependencies.sys.executable', str(executable)), \
             patch('crank_lang.incremental.semantic_dependencies.time_ns', lambda: now), \
             patch('crank_lang.incremental.semantic_dependencies.file_digest', wraps=dependencies.file_digest) as digest:
            identity = dependencies._compiler_identity(verify_executable_hash=strict)
        self.assertEqual(identity.executable_sha256, sha256(executable.read_bytes()).hexdigest())
        return identity.executable_sha256, digest.call_count

    def test_executable_digest_is_reused_while_metadata_is_unchanged(self):
        executable = self.executable_image()
        first, hashed = self.hashes(executable)
        self.assertEqual(hashed, 1)
        self.assertEqual(self.hashes(executable), (first, 0))
        self.assertEqual(self.hashes(executable), (first, 0))

    def test_strict_mode_always_rehashes_and_leaves_reuse_untouched(self):
        executable = self.executable_image()
        self.assertEqual(self.hashes(executable)[1], 1)
        cached = dependencies._EXECUTABLE_DIGEST
        self.assertEqual(self.hashes(executable, strict=True)[1], 1)
        self.assertEqual(self.hashes(executable, strict=True)[1], 1)
        with patch.dict(os.environ, {dependencies.STRICT_REHASH_ENV: '1'}):
            self.assertEqual(self.hashes(executable)[1], 1)
            self.assertEqual(self.hashes(executable)[1], 1)
        for value in ('0', ''):
            with patch.dict(os.environ, {dependencies.STRICT_REHASH_ENV: value}):
                self.assertEqual(self.hashes(executable)[1], 0)
        self.assertIs(dependencies._EXECUTABLE_DIGEST, cached)

    def test_executable_digest_rehashes_on_each_metadata_field_change(self):
        executable = self.executable_image()
        real_fstat = os.fstat
        for field in ('st_dev', 'st_ino', 'st_size', 'st_mtime_ns', 'st_ctime_ns'):
            with self.subTest(field=field):
                self.assertEqual(self.hashes(executable)[1], 0 if field != 'st_dev' else 1)
                def changed(status):
                    fields = {name: getattr(status, name) for name in
                              ('st_dev', 'st_ino', 'st_size', 'st_mtime_ns', 'st_ctime_ns')}
                    fields[field] += 1
                    return SimpleNamespace(**fields)
                with patch.object(dependencies.os, 'fstat', lambda *a: changed(real_fstat(*a))):
                    self.assertEqual(self.hashes(executable)[1], 1)
                    # The changed key is cached in turn and reused while it holds.
                    self.assertEqual(self.hashes(executable)[1], 0)
                # Reverting to the original metadata is another change.
                self.assertEqual(self.hashes(executable)[1], 1)

    def test_executable_digest_rehashes_on_resolved_path_change(self):
        executable = self.executable_image()
        link = self.root / 'python-link'
        os.link(executable, link)
        self.assertEqual(self.hashes(executable)[1], 1)
        self.assertEqual(self.hashes(link)[1], 1)
        self.assertEqual(self.hashes(executable)[1], 1)

    def test_executable_digest_rehashes_after_stat_failure(self):
        executable = self.executable_image()
        self.assertEqual(self.hashes(executable)[1], 1)
        def unavailable(*args, **kwargs):
            raise PermissionError('stat denied')
        with patch.object(dependencies.os, 'fstat', unavailable):
            self.assertEqual(self.hashes(executable)[1], 1)
            self.assertEqual(self.hashes(executable)[1], 1)
        # A failed stat discards the earlier digest; it is not trusted again.
        self.assertEqual(self.hashes(executable)[1], 1)
        self.assertEqual(self.hashes(executable)[1], 0)

    def test_executable_digest_is_not_reused_for_recent_or_unstable_metadata(self):
        executable = self.executable_image()
        status = handle_status(executable)
        recent = max(status.st_mtime_ns, status.st_ctime_ns)
        self.assertEqual(self.hashes(executable, now=recent)[1], 1)
        self.assertEqual(self.hashes(executable, now=recent)[1], 1)
        real_fstat = os.fstat
        calls = []
        def moving(*args):
            status = real_fstat(*args)
            calls.append(None)
            return SimpleNamespace(st_dev=status.st_dev, st_ino=status.st_ino, st_size=status.st_size,
                                   st_mtime_ns=status.st_mtime_ns + len(calls),
                                   st_ctime_ns=status.st_ctime_ns)
        with patch.object(dependencies.os, 'fstat', moving):
            self.assertEqual(self.hashes(executable)[1], 1)
        self.assertEqual(self.hashes(executable)[1], 1)
        self.assertEqual(self.hashes(executable)[1], 0)

    def test_compiler_identity_preserves_missing_executable_error(self):
        executable = self.root / 'missing-python'
        with patch('crank_lang.incremental.semantic_dependencies.sys.executable', str(executable)):
            with self.assertRaises(FileNotFoundError):
                dependencies._compiler_identity()


if __name__ == '__main__':
    unittest.main()
