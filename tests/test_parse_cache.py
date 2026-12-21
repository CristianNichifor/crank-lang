"""Parse reuse must never reuse module resolution or checked mutable ASTs."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Fault
from crank_lang.ir.ir import lower
from crank_lang.frontend.modules import ModuleLoader, ParseCache, compile_path


class ParseCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cache = ParseCache()

    def write(self, name, source):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
        return path

    def checked(self, path, cache=True):
        ast, checker, diagnostics, sources = compile_path(
            path, parse_cache=self.cache if cache else None)
        self.assertEqual(diagnostics, [])
        return lower(checker).dump(), sources

    def test_warm_parse_is_independent_of_checker_and_lowering_mutations(self):
        path = self.write('main.crk', 'type Box(comptime T:Type){value:T}\n'
                          'fn get(comptime T:Type,b:Box(T))->T{return b.value}\n'
                          'fn main()->i32{return get(i32,Box(i32){value:7})}')
        cold = self.checked(path, cache=False)
        self.assertEqual(self.checked(path), cold)
        self.assertEqual(self.checked(path), cold)
        self.assertEqual((self.cache.hits, self.cache.misses), (1, 1))
        ast, _, _, _ = compile_path(path, parse_cache=self.cache)
        ast.children.clear()
        self.assertEqual(self.checked(path), cold)

    def test_same_size_same_mtime_edit_rechecks_importer(self):
        lib = self.write('lib.crk', 'export fn value()->i32{return 1}')
        main = self.write('main.crk', 'import lib.{value}\nfn main()->i32{return value()}')
        before = self.checked(main)
        timestamp = lib.stat()
        lib.write_text('export fn value()->i32{return 2}')
        os.utime(lib, ns=(timestamp.st_atime_ns, timestamp.st_mtime_ns))
        after = self.checked(main)
        self.assertNotEqual(before, after)
        self.assertEqual(after, self.checked(main, cache=False))
        # A cached importer must still see incompatible dependency changes.
        lib.write_text('export fn value()->bool{return true}')
        _, _, diagnostics, _ = compile_path(main, parse_cache=self.cache)
        self.assertTrue(diagnostics)

    def test_documented_parse_hits_keep_metadata_private_and_dependencies_current(self):
        cache = ParseCache(collect_identities=True)
        dependency = self.write('lib.crk', 'pub const LIMIT: i32 = 7\n')
        path = self.write('main.crk', 'import lib.{LIMIT}\n/// {LIMIT}\nfn main() {}\n')

        def loaded():
            loader = ModuleLoader(parse_cache=cache, stable_identities=True, item_docs=True)
            _, _, diagnostics, _ = loader.load(path)
            self.assertEqual(diagnostics, [])
            self.assertIn(str(path.resolve()), loader.module_identities)
            return loader.item_docs

        # A normal cached parse has no comment metadata. A checked-doc load
        # enriches the entry once, including declaration identities.
        _, _, diagnostics, _ = compile_path(path, parse_cache=cache)
        self.assertEqual(diagnostics, [])
        first = loaded()
        self.assertEqual(first["constants"]["LIMIT"][0], 7)
        self.assertEqual(first["comments"][0].text, "/// {LIMIT}")
        first["comments"][0].text = "corrupted"
        first["declarations"].clear()
        first["constants"]["LIMIT"] = (99, None)
        hits, misses = cache.hits, cache.misses
        unchanged = loaded()
        self.assertEqual((cache.hits - hits, cache.misses - misses), (2, 0))
        self.assertEqual(unchanged["comments"][0].text, "/// {LIMIT}")
        self.assertTrue(unchanged["declarations"])
        self.assertEqual(unchanged["constants"]["LIMIT"][0], 7)

        stamp = dependency.stat()
        dependency.write_text('pub const LIMIT: i32 = 8\n')
        os.utime(dependency, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        hits, misses = cache.hits, cache.misses
        updated = loaded()
        self.assertEqual((cache.hits - hits, cache.misses - misses), (1, 1))
        self.assertEqual(updated["constants"]["LIMIT"][0], 8)
        self.assertEqual(updated["comments"][0].text, "/// {LIMIT}")

    def test_module_identity_and_privacy_are_resolved_again(self):
        self.write('a.crk', 'export fn a()->i32{return 1}')
        self.write('b.crk', 'export fn b()->i32{return 2}')
        main = self.write('main.crk', 'import a.{a}\nimport b.{b}\nfn main()->i32{return a()+b()}')
        self.checked(main)
        main.write_text('import b.{b}\nimport a.{a}\nfn main()->i32{return a()+b()}')
        self.assertEqual(self.checked(main), self.checked(main, cache=False))
        self.write('b.crk', 'fn b()->i32{return 2}')
        with self.assertRaises(Fault) as ctx:
            self.checked(main)
        self.assertEqual(ctx.exception.diagnostic.code, 'E204')

    def test_deleted_import_and_new_cycle_are_not_hidden(self):
        lib = self.write('lib.crk', 'export fn value()->i32{return 1}')
        main = self.write('main.crk', 'import lib.{value}\nexport fn main()->i32{return value()}')
        self.checked(main)
        lib.unlink()
        with self.assertRaises(Fault) as ctx:
            self.checked(main)
        self.assertEqual(ctx.exception.diagnostic.code, 'E202')
        lib.write_text('import main.{main}\nexport fn value()->i32{return main()}')
        with self.assertRaises(Fault) as ctx:
            self.checked(main)
        self.assertEqual(ctx.exception.diagnostic.code, 'E201')

    def test_paths_and_diagnostics_do_not_leak_between_equal_sources(self):
        source = 'fn main()->i32{return missing()}'
        a = self.write('a.crk', source)
        b = self.write('b.crk', source)
        for path in (a, b, a):
            _, _, diagnostics, _ = compile_path(path, parse_cache=self.cache)
            self.assertTrue(diagnostics)
            self.assertEqual(diagnostics[0].token.file, str(path.resolve()))

    def test_failures_not_cached_and_reserved_names_still_rejected(self):
        path = self.write('main.crk', 'fn main(')
        for _ in range(2):
            with self.assertRaises(Fault):
                self.checked(path)
        self.assertEqual(self.cache.hits, 0)
        path.write_text('fn m1__hidden(){} fn main(){}')
        with self.assertRaises(Fault) as ctx:
            self.checked(path)
        self.assertEqual(ctx.exception.diagnostic.code, 'E207')
        path.write_text('fn main(){}')
        self.checked(path)
        self.checked(path)
        self.assertEqual(self.cache.hits, 1)

    def test_bounded_eviction_and_configuration(self):
        for invalid in (0, -1, True, 1.5):
            with self.assertRaises(ValueError):
                ParseCache(invalid)
        self.cache = ParseCache(max_entries=1)
        a = self.write('a.crk', 'fn main(){}')
        b = self.write('b.crk', 'fn main(){}')
        for path in (a, b, a):
            self.checked(path)
        self.assertEqual((self.cache.hits, self.cache.misses), (0, 3))

    def test_snapshot_recursion_limit_falls_back_to_fresh_parsing(self):
        path = self.write('main.crk', 'fn main()->i32{return 7}')
        cold = self.checked(path)
        # A cache hit must not expose its private AST if copying fails.
        with patch('crank_lang.frontend.modules.copy.deepcopy', side_effect=RecursionError):
            ast, _, diagnostics, _ = compile_path(path, parse_cache=self.cache)
            self.assertEqual(diagnostics, [])
            ast.children.clear()
        self.assertEqual(self.checked(path), cold)
        # This valid left-associated expression exceeds deepcopy's nesting
        # budget on normal Python settings before it exceeds the checker's.
        path.write_text('fn main()->i32{return '+'1+'*200+'1}')
        _, _, baseline, _ = compile_path(path)
        self.assertEqual(baseline, [])
        for _ in range(2):
            _, _, diagnostics, _ = compile_path(path, parse_cache=self.cache)
            self.assertEqual([d.code for d in diagnostics], [d.code for d in baseline])


if __name__ == '__main__':
    unittest.main()
