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


class DependencyManifestTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.cache = ParseCache()

    def write(self, name, source):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
        return path

    def capture(self, path):
        return capture_manifest(path, parse_cache=self.cache)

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

    def test_new_local_core_shadow_is_resolved_again(self):
        entry = self.write('main.crk', 'import core.text.{Text}\nfn main(){}')
        before = self.capture(entry)
        shadow = self.write('core/text.crk', 'export type Text {value:i32}')
        after = self.capture(entry)
        self.assertNotEqual(before.key, after.key)
        self.assertEqual(after.imports[0].resolved_path, str(shadow))

    def test_local_core_shadow_appearing_during_lowering_rejects_capture(self):
        entry = self.write('main.crk', 'import core.text.{Text}\nfn main(){}')
        def mutate(checker):
            result = lower(checker)
            self.write('core/text.crk', 'export type Text {value:i32}')
            return result
        with patch('crank_lang.incremental.semantic_dependencies.lower', side_effect=mutate):
            with self.assertRaises(DependencyChanged):
                self.capture(entry)

    def test_selected_local_file_removed_or_replaced_by_directory_rejects_capture(self):
        entry = self.write('main.crk', 'import core.text.{Text}\nfn main(){}')
        for replacement in ('missing', 'directory'):
            with self.subTest(replacement=replacement):
                shadow = self.write('core/text.crk', 'export type Text {value:i32}')
                def mutate(checker):
                    result = lower(checker)
                    shadow.unlink()
                    if replacement == 'directory':
                        shadow.mkdir()
                    return result
                with patch('crank_lang.incremental.semantic_dependencies.lower', side_effect=mutate), \
                     patch('crank_lang.incremental.semantic_dependencies.DependencyManifest', wraps=dependencies.DependencyManifest) as publish:
                    with self.assertRaises(DependencyChanged):
                        self.capture(entry)
                    publish.assert_not_called()
                if shadow.is_dir():
                    shadow.rmdir()
                # The failed capture does not prevent a subsequent valid capture.
                self.capture(entry)

    def test_dangling_local_core_link_becoming_file_rejects_capture(self):
        entry = self.write('main.crk', 'import core.text.{Text}\nfn main(){}')
        shadow = self.root / 'core/text.crk'
        shadow.parent.mkdir()
        target = self.root / 'replacement.crk'
        shadow.symlink_to(target)
        before = self.capture(entry)
        probe = next(probe for probe in before.resolution_probes if probe.path == str(shadow))
        self.assertFalse(probe.is_file)
        def mutate(checker):
            result = lower(checker)
            target.write_text('export type Text {value:i32}')
            return result
        with patch('crank_lang.incremental.semantic_dependencies.lower', side_effect=mutate):
            with self.assertRaises(DependencyChanged):
                self.capture(entry)
        after = self.capture(entry)
        self.assertNotEqual(before.key, after.key)
        self.assertEqual(after.imports[0].resolved_path, str(target))

    def test_resolution_probes_are_ordered_frozen_and_detached(self):
        self.write('shared.crk', 'export fn value()->i32{return 1}')
        library = self.write('nested/lib.crk', 'import other.{other}\nexport fn second()->i32{return other()}')
        other = self.write('nested/other.crk', 'export fn other()->i32{return 2}')
        entry = self.write('main.crk', 'import shared.{value}\nimport nested.lib.{second}\nfn main(){}')
        manifest = self.capture(entry)
        expected = [str(self.root / 'shared.crk'), str(library), str(other)]
        self.assertEqual([probe.path for probe in manifest.resolution_probes], expected)
        self.assertTrue(all(probe.is_file for probe in manifest.resolution_probes))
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
        entry = self.write('main.crk', '// note\nfn main(){}\n')
        before = self.capture(entry)
        entry.write_bytes(entry.read_bytes().replace(b'\n', b'\r\n'))
        after = self.capture(entry)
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
        entry.write_text('fn consume(b:Buffer(u8)){} fn main()->!void {'
                         'let b=try buffer(u8,1) consume(move b) consume(move b) return}')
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
            status = Path(executable).resolve().lstat()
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
        real_stat, real_fstat = os.stat, os.fstat
        for field in ('st_dev', 'st_ino', 'st_size', 'st_mtime_ns', 'st_ctime_ns'):
            with self.subTest(field=field):
                self.assertEqual(self.hashes(executable)[1], 0 if field != 'st_dev' else 1)
                def changed(status):
                    fields = {name: getattr(status, name) for name in
                              ('st_dev', 'st_ino', 'st_size', 'st_mtime_ns', 'st_ctime_ns')}
                    fields[field] += 1
                    return SimpleNamespace(**fields)
                with patch.object(dependencies.os, 'stat', lambda *a, **k: changed(real_stat(*a, **k))), \
                     patch.object(dependencies.os, 'fstat', lambda *a: changed(real_fstat(*a))):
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
        with patch.object(dependencies.os, 'stat', unavailable):
            self.assertEqual(self.hashes(executable)[1], 1)
            self.assertEqual(self.hashes(executable)[1], 1)
        # A failed stat discards the earlier digest; it is not trusted again.
        self.assertEqual(self.hashes(executable)[1], 1)
        self.assertEqual(self.hashes(executable)[1], 0)

    def test_executable_digest_is_not_reused_for_recent_or_unstable_metadata(self):
        executable = self.executable_image()
        recent = max(executable.stat().st_mtime_ns, executable.stat().st_ctime_ns)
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
