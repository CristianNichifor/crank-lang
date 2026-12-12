"""Fresh resolution records are dependency observations, not semantic verdicts."""
from dataclasses import FrozenInstanceError, replace
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Fault
from crank_lang.ir.ir import lower
from crank_lang.frontend import modules
from crank_lang.frontend.modules import ModuleLoader, ParseCache, compile_path
from crank_lang.incremental import resolver_freshness as freshness


class ResolverFreshnessTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.builtin = self.root / 'compiler'
        self.builtin.mkdir()
        self.patch = patch.object(modules, '__file__', str(self.builtin / 'crank_lang/frontend/modules.py'))
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def write(self, name, source):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
        return path

    def simple(self):
        lib = self.write('lib.crk', 'export fn value()->i32{return 1}')
        entry = self.write('main.crk', 'import lib.{value}\nfn main()->i32{return value()}')
        return entry, lib

    def core(self):
        entry = self.write('main.crk', 'import core.fixture.{value}\nfn main()->i32{return value()}')
        builtin = self.write('compiler/core/fixture.crk', 'export fn value()->i32{return 1}')
        return entry, builtin, self.root / 'core/fixture.crk'

    def test_shared_choice_short_circuits_without_unused_builtin_probe(self):
        entry, builtin, shadow = self.core()
        original = Path.is_file
        for selected_local in (False, True):
            if selected_local: self.write('core/fixture.crk', builtin.read_text())
            calls, observed = [], []
            def is_file(path):
                calls.append(path)
                return original(path)
            with patch.object(Path, 'is_file', is_file):
                target = modules.resolve_import(entry, 'core.fixture',
                    observe=lambda path, value: observed.append((path, value)))
            # An absent .crk shadow is followed by the legacy .uni probe.
            legacy = shadow.with_suffix('.uni')
            self.assertEqual(calls, [shadow] if selected_local else [shadow, legacy])
            self.assertEqual(observed, [(shadow, True)] if selected_local else [(shadow, False), (legacy, False)])
            self.assertEqual(target, shadow if selected_local else builtin)
        with patch.object(Path, 'is_file', side_effect=PermissionError('probe failure')):
            with self.assertRaises(PermissionError): modules.resolve_import(entry, 'core.fixture')

    def test_missing_noncore_choice_still_tests_local_candidate(self):
        entry = self.write('main.crk', 'fn main(){}')
        candidate = self.root / 'missing.crk'
        observed = []
        with patch.object(Path, 'is_file', return_value=False) as predicate:
            self.assertEqual(modules.resolve_import(entry, 'missing',
                observe=lambda path, value: observed.append((path, value))), candidate)
        self.assertEqual(predicate.call_count, 2)
        self.assertEqual(observed, [(candidate, False), (candidate.with_suffix('.uni'), False)])

    def test_graph_ordinals_import_occurrences_and_decoded_spans_match_loader(self):
        self.write('leaf.crk', 'export fn one(){}\nexport fn two(){}')
        self.write('a.crk', 'import leaf.{two,one}\nexport fn a(){}')
        entry = self.write('main.crk', '// café\nimport a.{a}\nimport leaf.{one}\nfn main(){a() one()}')
        record = freshness.capture_resolution(entry)
        loader = ModuleLoader()
        _, _, diagnostics, sources = loader.load(entry)
        self.assertEqual(diagnostics, [])
        self.assertEqual([s.path for s in record.sources], list(sources))
        self.assertEqual([s.ordinal for s in record.sources], [0, 1, 2])
        self.assertEqual([e.module for e in record.imports], ['a', 'leaf', 'leaf'])
        self.assertEqual([e.selected_ordinal for e in record.imports], [1, 2, 2])
        self.assertEqual(record.imports[1].symbols, ('two', 'one'))
        edge = record.imports[0]
        self.assertEqual((edge.token_file, edge.start, edge.end, edge.line, edge.column),
                         (str(entry), 8, 14, 2, 1))
        self.assertEqual(record.revalidate(), record)

    def test_absent_local_core_probe_then_new_shadow(self):
        entry, builtin, shadow = self.core()
        record = freshness.capture_resolution(entry)
        edge, = record.imports
        self.assertEqual(edge.probes, (freshness.SearchProbe(str(shadow), False),
                                       freshness.SearchProbe(str(shadow.with_suffix('.uni')), False)))
        self.assertEqual(edge.selected_path, str(builtin))
        self.write('core/fixture.crk', builtin.read_text())
        with self.assertRaises(freshness.ResolutionChanged): record.revalidate()

    def test_deleting_selected_shadow_reveals_builtin(self):
        entry, builtin, shadow = self.core()
        self.write('core/fixture.crk', builtin.read_text())
        record = freshness.capture_resolution(entry)
        shadow.unlink()
        with self.assertRaises(freshness.ResolutionChanged): record.revalidate()
        self.assertEqual(freshness.capture_resolution(entry).imports[0].resolved_path, str(builtin))

    def test_directory_to_file_changes_negative_probe(self):
        entry, builtin, shadow = self.core()
        shadow.mkdir(parents=True)
        record = freshness.capture_resolution(entry)
        self.assertFalse(record.imports[0].probes[0].is_file)
        shadow.rmdir()
        shadow.write_text(builtin.read_text())
        with self.assertRaises(freshness.ResolutionChanged): record.revalidate()

    def test_dangling_symlink_becoming_regular_file_changes_probe(self):
        entry, builtin, shadow = self.core()
        shadow.parent.mkdir()
        target = self.root / 'later.crk'
        shadow.symlink_to(target)
        record = freshness.capture_resolution(entry)
        target.write_text(builtin.read_text())
        with self.assertRaises(freshness.ResolutionChanged): record.revalidate()

    def test_unused_lower_priority_file_and_directory_changes_are_irrelevant(self):
        entry, builtin, shadow = self.core()
        self.write('core/fixture.crk', builtin.read_text())
        record = freshness.capture_resolution(entry)
        builtin.write_text('broken unused builtin')
        self.write('core/unrelated.crk', 'irrelevant')
        self.assertEqual(record.revalidate(), record)
        # Only the local search candidate is probed, not the unused builtin.
        self.assertEqual(len(record.imports[0].probes), 1)

    def test_selected_import_symlink_retarget_with_identical_bytes(self):
        entry, lib = self.simple()
        other = self.write('other.crk', lib.read_text())
        lib.unlink()
        lib.symlink_to(other)
        record = freshness.capture_resolution(entry)
        another = self.write('another.crk', other.read_text())
        lib.unlink()
        lib.symlink_to(another)
        with self.assertRaises(freshness.ResolutionChanged): record.revalidate()

    def test_entry_alias_spelling_and_retarget_are_identity(self):
        entry, _ = self.simple()
        alias = self.root / 'alias.crk'
        alias.symlink_to(entry)
        record = freshness.capture_resolution(alias)
        self.assertNotEqual(record, freshness.capture_resolution(entry))
        other = self.write('other-main.crk', entry.read_text())
        alias.unlink()
        alias.symlink_to(other)
        with self.assertRaises(freshness.ResolutionChanged): record.revalidate()

    def test_raw_newline_only_change_invalidates_identical_decoded_text(self):
        entry, lib = self.simple()
        lib.write_bytes(b'export fn value()->i32{return 1}\n')
        record = freshness.capture_resolution(entry)
        lib.write_bytes(lib.read_bytes().replace(b'\n', b'\r\n'))
        current = freshness.capture_resolution(entry)
        self.assertEqual(record.sources[1].text_sha256, current.sources[1].text_sha256)
        self.assertNotEqual(record.sources[1].bytes_sha256, current.sources[1].bytes_sha256)
        with self.assertRaises(freshness.ResolutionChanged): record.revalidate()

    def test_same_size_same_mtime_and_private_unused_edits_invalidate(self):
        entry, lib = self.simple()
        record = freshness.capture_resolution(entry)
        stat = lib.stat()
        lib.write_text(lib.read_text().replace('return 1', 'return 2'))
        os.utime(lib, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        with self.assertRaises(freshness.ResolutionChanged): record.revalidate()
        record = freshness.capture_resolution(entry)
        lib.write_text(lib.read_text()+'\nfn unused(){}')
        with self.assertRaises(freshness.ResolutionChanged): record.revalidate()

    def test_selective_symbol_order_and_import_order_remain_distinct(self):
        self.write('lib.crk', 'export fn one(){}\nexport fn two(){}')
        self.write('other.crk', 'export fn other(){}')
        entry = self.write('main.crk', 'import lib.{one,two}\nimport other.{other}\nfn main(){}')
        record = freshness.capture_resolution(entry)
        entry.write_text(entry.read_text().replace('{one,two}', '{two,one}'))
        with self.assertRaises(freshness.ResolutionChanged): record.revalidate()
        record = freshness.capture_resolution(entry)
        entry.write_text('import other.{other}\nimport lib.{two,one}\nfn main(){}')
        with self.assertRaises(freshness.ResolutionChanged): record.revalidate()

    def test_failed_resolution_and_cycle_preserve_cold_loader_diagnostics(self):
        for source in ('import missing.{value}\nfn main(){}', 'import lib\nfn main(){}'):
            entry = self.write('main.crk', source)
            with self.assertRaises(Fault) as cold: compile_path(entry)
            with self.assertRaises(Fault) as observed: freshness.capture_resolution(entry)
            self.assertEqual(observed.exception.diagnostic, cold.exception.diagnostic)
        entry, lib = self.simple()
        record = freshness.capture_resolution(entry)
        lib.unlink()
        with self.assertRaises(Fault) as observed: record.revalidate()
        self.assertEqual(observed.exception.diagnostic.code, 'E202')
        lib.write_text('import main.{main}\nexport fn value()->i32{return 1}')
        with self.assertRaises(Fault) as cold: compile_path(entry)
        with self.assertRaises(Fault) as observed: freshness.capture_resolution(entry)
        self.assertEqual(observed.exception.diagnostic, cold.exception.diagnostic)

    def test_deterministic_source_edit_between_discoveries_publishes_no_record(self):
        entry, lib = self.simple()
        read = freshness._read_source
        fired = False
        def mutate(path):
            nonlocal fired
            result = read(path)
            if path == lib and not fired:
                fired = True
                lib.write_text(lib.read_text().replace('return 1', 'return 2'))
            return result
        with patch.object(freshness, '_read_source', side_effect=mutate):
            with self.assertRaises(freshness.ResolutionChanged): freshness.capture_resolution(entry)

    def test_new_shadow_between_discoveries_is_not_published(self):
        entry, builtin, shadow = self.core()
        discover = freshness._discover
        count = 0
        def mutate(*args):
            nonlocal count
            result = discover(*args)
            count += 1
            if count == 1: self.write('core/fixture.crk', builtin.read_text())
            return result
        with patch.object(freshness, '_discover', side_effect=mutate):
            with self.assertRaises(freshness.ResolutionChanged): freshness.capture_resolution(entry)

    def test_each_source_is_read_once_per_fresh_discovery(self):
        entry, _ = self.simple()
        with patch.object(freshness, '_read_source', wraps=freshness._read_source) as read:
            record = freshness.capture_resolution(entry)
        self.assertEqual(read.call_count, 2 * len(record.sources))

    def test_records_are_immutable_detached_and_unknown_context_fails_closed(self):
        entry, _ = self.simple()
        record = freshness.capture_resolution(entry)
        with self.assertRaises(FrozenInstanceError): record.sources[0].path = 'changed'
        payload = record.to_dict()
        payload['imports'][0]['probes'][0]['path'] = 'changed'
        self.assertEqual(record.revalidate(), record)
        for context in ({}, replace(record.context, version='future'),
                        replace(record.context, options=(('unknown', True),))):
            with self.assertRaises(ValueError): record.revalidate(context=context)
        with self.assertRaises(freshness.ResolutionChanged): replace(record, policy='future').revalidate()

    def test_discovery_does_not_certify_private_imports_or_reuse_semantic_results(self):
        entry, lib = self.simple()
        lib.write_text('fn value()->i32{return 1}')
        record = freshness.capture_resolution(entry)
        self.assertEqual(record.revalidate(), record)
        with self.assertRaises(Fault) as caught: compile_path(entry)
        self.assertEqual(caught.exception.diagnostic.code, 'E204')
        lib.write_text('export fn value()->bool{return true}')
        _, _, diagnostics, _ = compile_path(entry)
        self.assertTrue(diagnostics)
        # Matching discovery records never remove the ordinary check/lower call.
        lib.write_text('export fn value()->i32{return 1}')
        record = freshness.capture_resolution(entry)
        cache = ParseCache()
        for _ in range(2):
            self.assertEqual(record.revalidate(), record)
            _, checker, diagnostics, _ = compile_path(entry, parse_cache=cache)
            self.assertEqual(diagnostics, [])
            self.assertTrue(lower(checker).functions)
        self.assertEqual(cache.hits, 2)
