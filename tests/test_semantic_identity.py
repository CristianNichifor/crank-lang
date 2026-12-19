"""Opt-in syntax identities describe real source declarations, never reuse proofs."""
import os
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from crank_lang.frontend import frontend
from crank_lang.frontend.frontend import Fault
from crank_lang.ir.ir import lower
from crank_lang.frontend.modules import ModuleLoader, ParseCache, compile_path
from crank_lang.incremental.semantic_identity import build_module_identity


class SemanticIdentityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.cache = ParseCache(collect_identities=True)

    def write(self, name, source):
        path = self.root / name
        path.write_text(source)
        return path

    def identity(self, source, name='lib.crk'):
        path = self.write(name, source)
        _, identity = self.cache.parse_with_identity(path.resolve(), path.read_text())
        return identity

    def declaration(self, identity, name):
        matches = [decl for decl in identity.declarations if decl.declaration_id.name == name]
        self.assertEqual(len(matches), 1)
        return matches[0]

    def load(self, path):
        loader = ModuleLoader(parse_cache=self.cache)
        program, checker, diagnostics, _ = loader.load(path)
        self.assertEqual(diagnostics, [])
        return loader, lower(checker)

    def test_declaration_ids_survive_unrelated_module_and_declaration_insertion(self):
        lib = self.write('lib.crk', 'export fn value()->i32{return 7}')
        main = self.write('main.crk', 'import lib.{value}\nfn main()->i32{return value()}')
        first, _ = self.load(main)
        before = self.declaration(first.module_identities[str(lib.resolve())], 'value')
        self.write('extra.crk', 'export fn extra()->i32{return 1}')
        main.write_text('import extra.{extra}\nimport lib.{value}\nfn main()->i32{return value()+extra()}')
        lib.write_text('fn unrelated()->i32{return 3}\nexport fn value()->i32{return 7}')
        second, _ = self.load(main)
        after = self.declaration(second.module_identities[str(lib.resolve())], 'value')
        self.assertEqual(before.declaration_id, after.declaration_id)
        self.assertEqual(before.signature_sha256, after.signature_sha256)
        self.assertEqual(before.body_sha256, after.body_sha256)
        self.assertNotEqual(before.diagnostic_revision_sha256, after.diagnostic_revision_sha256)
        self.assertEqual(after.declaration_id.module_path, str(lib.resolve()))
        self.assertFalse(after.ambiguous)

    def test_literal_and_generic_body_edits_change_body_only(self):
        for initial, changed, name in (
            ('fn value()->i32{return 1}', 'fn value()->i32{return 2}', 'value'),
            ('fn identity(comptime T:Type,x:T)->T{return x}',
             'fn identity(comptime T:Type,x:T)->T{return x+x}', 'identity'),
        ):
            with self.subTest(name=name):
                before = self.declaration(self.identity(initial), name)
                after = self.declaration(self.identity(changed), name)
                self.assertEqual(before.declaration_id, after.declaration_id)
                self.assertEqual(before.signature_sha256, after.signature_sha256)
                self.assertNotEqual(before.body_sha256, after.body_sha256)
        # Also instantiate the generic through the ordinary fresh semantic path.
        source = ('fn identity(comptime T:Type,x:T)->T{return x}\n'
                  'fn main()->i32{return identity(i32,3)}')
        path = self.write('main.crk', source)
        _, before = self.load(path)
        path.write_text(source.replace('return x}', 'return x+x}'))
        _, after = self.load(path)
        self.assertNotEqual(before.dump(), after.dump())

    def test_type_enum_privacy_capability_constraint_and_abi_affect_signatures(self):
        cases = (
            ('type Pair {left:i32,right:i32}', 'type Pair {left:i64,right:i32}', 'Pair'),
            ('type Pair {left:i32,right:i32}', 'type Pair {right:i32,left:i32}', 'Pair'),
            ('enum Choice {First,Second(i32)}', 'enum Choice {Second(i32),First}', 'Choice'),
            ('enum Choice {First,Second(i32)}', 'enum Choice {First,Second(i64)}', 'Choice'),
            ('fn value()->i32{return 1}', 'export fn value()->i32{return 1}', 'value'),
            ('context Counter {value:mut i32} context Other {value:mut i32} fn value()->i32 using Counter{return 1}',
             'context Counter {value:mut i32} context Other {value:mut i32} fn value()->i32 using Other{return 1}', 'value'),
            ('fn limited(comptime N:usize)->usize where N>=1{return N}',
             'fn limited(comptime N:usize)->usize where N>=2{return N}', 'limited'),
            ('extern "C" fn foreign_value(x:i32)->i32;',
             'extern "C" fn foreign_value(x:i64)->i32;', 'foreign_value'),
        )
        for initial, changed, name in cases:
            with self.subTest(name=name, changed=changed):
                before = self.declaration(self.identity(initial), name)
                after = self.declaration(self.identity(changed), name)
                self.assertEqual(before.declaration_id, after.declaration_id)
                self.assertNotEqual(before.signature_sha256, after.signature_sha256)

    def test_warm_parse_reuses_identity_object_without_rebuilding_or_exposing_ast(self):
        path = self.write('lib.crk', 'export fn value()->i32{return 7}')
        source = path.read_text()
        ast, identity = self.cache.parse_with_identity(path.resolve(), source)
        ast.children.clear()
        with patch('crank_lang.incremental.semantic_identity.build_module_identity', side_effect=AssertionError('identity rebuilt on hit')):
            second_ast, second_identity = self.cache.parse_with_identity(path.resolve(), source)
            third_ast, third_identity = self.cache.parse_with_identity(path.resolve(), source)
        self.assertIs(second_identity, identity)
        self.assertIs(third_identity, identity)
        self.assertEqual(len(second_ast.children), 1)
        second_ast.children.clear()
        self.assertEqual(len(third_ast.children), 1)
        self.assertEqual((self.cache.hits, self.cache.misses), (2, 1))
        self.assertIsInstance(identity.declarations, tuple)
        with self.assertRaises((AttributeError, TypeError)):
            identity.declarations = ()
        with self.assertRaises((AttributeError, TypeError)):
            identity.declarations[0].body_sha256 = 'poison'

    def test_trivia_revisions_array_spelling_and_duplicate_ambiguity_remain_distinct(self):
        before_module = self.identity('fn value()->i32{return 1}')
        after_module = self.identity('// relocated\nfn value() -> i32 { // detail\n return 1 }')
        before = self.declaration(before_module, 'value')
        after = self.declaration(after_module, 'value')
        self.assertEqual(before.declaration_id, after.declaration_id)
        self.assertEqual(before.signature_sha256, after.signature_sha256)
        self.assertEqual(before.body_sha256, after.body_sha256)
        self.assertNotEqual(before_module.source_sha256, after_module.source_sha256)
        self.assertNotEqual(before.spelling_sha256, after.spelling_sha256)
        self.assertNotEqual(before.diagnostic_revision_sha256, after.diagnostic_revision_sha256)
        simple = self.declaration(self.identity('fn inspect(x:[2]i32) {}'), 'inspect')
        computed = self.declaration(self.identity('fn inspect(x:[1+1]i32) {}'), 'inspect')
        self.assertNotEqual(simple.signature_sha256, computed.signature_sha256)
        duplicate = self.identity('fn value()->i32{return 1}\nfn value()->i32{return 2}')
        self.assertEqual(len(duplicate.declarations), 2)
        self.assertEqual([d.occurrence for d in duplicate.declarations], [0, 1])
        self.assertTrue(all(d.ambiguous for d in duplicate.declarations))
        self.assertEqual(duplicate.declarations[0].declaration_id,
                         duplicate.declarations[1].declaration_id)
        self.assertTrue(compile_path(self.root / 'lib.crk', parse_cache=self.cache)[2])

    def test_collection_is_explicit_opt_in(self):
        path = self.write('main.crk', 'fn main()->i32{return 7}')
        cache = ParseCache()
        with patch('crank_lang.incremental.semantic_identity.build_module_identity', side_effect=AssertionError('default collected identity')):
            loader = ModuleLoader(parse_cache=cache)
            _, _, diagnostics, _ = loader.load(path)
            self.assertEqual(diagnostics, [])
            self.assertEqual(loader.module_identities, {})
            loader_without_cache = ModuleLoader()
            loader_without_cache.load(path)
            self.assertEqual(loader_without_cache.module_identities, {})
        with self.assertRaises(ValueError):
            cache.parse_with_identity(path, path.read_text())

    def test_opted_in_cold_parse_lexes_once_and_warm_hit_does_not_lex(self):
        path = self.write('lib.crk', 'export fn value()->i32{return 7}')
        source = path.read_text()
        spy = Mock(wraps=frontend.lex)
        # Both bindings share one spy: this detects helper-side relexing too.
        with patch('crank_lang.frontend.frontend.lex', spy), patch('crank_lang.incremental.semantic_identity.lex', spy):
            _, identity = self.cache.parse_with_identity(path.resolve(), source)
            self.assertEqual(spy.call_count, 1)
            _, warm_identity = self.cache.parse_with_identity(path.resolve(), source)
            self.assertEqual(spy.call_count, 1)
        self.assertIs(warm_identity, identity)

    def test_public_identity_inputs_reject_mutable_payloads_and_boolean_indices(self):
        path = self.write('lib.crk', 'export fn value()->i32{return 7}')
        source = path.read_text()
        ast, identity = self.cache.parse_with_identity(path.resolve(), source)
        declaration = identity.declarations[0]
        invalid = (
            lambda: build_module_identity(path, source, ast, source_sha256=['mutable']),
            lambda: replace(identity, declarations=list(identity.declarations)),
            lambda: replace(declaration.declaration_id, name=['mutable']),
            lambda: replace(declaration, body_sha256=['mutable']),
            lambda: replace(declaration, occurrence=True),
        )
        for operation in invalid:
            with self.subTest(operation=invalid.index(operation)):
                with self.assertRaises(ValueError):
                    operation()
        ast.children[0].value = ['mutable']
        with self.assertRaises(ValueError):
            build_module_identity(path, source, ast)
        self.assertEqual(identity.declarations[0].declaration_id.name, 'value')

    def test_loader_source_text_identity_separates_newline_bytes_from_semantic_pins(self):
        source = 'export fn value()->i32{return 7}\n'
        path = self.root / 'lib.crk'
        path.write_bytes(source.encode('utf-8'))
        first_loader, _ = self.load(path)
        first = first_loader.module_identities[str(path.resolve())]
        before_bytes = path.read_bytes()
        path.write_bytes(source.replace('\n', '\r\n').encode('utf-8'))
        second_loader, _ = self.load(path)
        second = second_loader.module_identities[str(path.resolve())]
        self.assertNotEqual(path.read_bytes(), before_bytes)
        self.assertIs(first, second)
        self.assertEqual(first.source_sha256, second.source_sha256)

    def test_same_size_mtime_source_changes_and_import_failures_remain_fresh(self):
        lib = self.write('lib.crk', 'export fn value()->i32{return 1}')
        main = self.write('main.crk', 'import lib.{value}\nfn main()->i32{return value()}')
        first_loader, first = self.load(main)
        old_identity = first_loader.module_identities[str(lib.resolve())]
        timestamp = lib.stat()
        lib.write_text('export fn value()->i32{return 2}')
        os.utime(lib, ns=(timestamp.st_atime_ns, timestamp.st_mtime_ns))
        second_loader, second = self.load(main)
        new_identity = second_loader.module_identities[str(lib.resolve())]
        self.assertNotEqual(old_identity.source_sha256, new_identity.source_sha256)
        self.assertNotEqual(first.dump(), second.dump())
        self.assertEqual(second.dump(), lower(compile_path(main)[1]).dump())
        lib.write_text('export fn value()->bool{return true}')
        self.assertTrue(compile_path(main, parse_cache=self.cache)[2])
        lib.write_text('fn value()->i32{return 2}')
        with self.assertRaises(Fault) as caught:
            compile_path(main, parse_cache=self.cache)
        self.assertEqual(caught.exception.diagnostic.code, 'E204')
        lib.unlink()
        with self.assertRaises(Fault) as caught:
            compile_path(main, parse_cache=self.cache)
        self.assertEqual(caught.exception.diagnostic.code, 'E202')


if __name__ == '__main__':
    unittest.main()
