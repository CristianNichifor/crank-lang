"""Revalidate a library manifest and its pins on every incremental watch round."""
import hashlib
import json
from types import SimpleNamespace
import subprocess
import unittest
from unittest.mock import patch

from crank_lang.backends.c.native_build import digest_file
from crank_lang.incremental import program_join
from crank_lang.incremental.module_store import ModuleStore, WholeProgram
from crank_lang.tooling.watch_linked import accepts_linked
from tests.test_build_watch import PROGRAM, Script, ordinary, printed
from tests.test_c_inputs import Case, CLANG, LINKS, file, system


class ManifestDiscovery(Case):
    def setUp(self):
        super().setUp()
        self.path = self.write('low/c-inputs.toml', system())
        self.entry = self.top / 'app/main.crk'
        self.store = program_join.keep(ModuleStore(self.entry), include_tests=False)
        self.store.entry_exports = self.store.scalar_imports = True
        self.store.manifest_inputs = self.store.dependency_imports = True
        self.args = SimpleNamespace(foreign_object=[], foreign_bitcode=[], link_library=[], foreign_header=[])
        self.assertEqual(self.lock()[0], 0)

    def discover(self):
        class Discovered(Exception):
            pass

        with patch.object(self.store, 'module', side_effect=Discovered):
            try: self.store.check_modules()
            except Discovered: return self.store.c_inputs
            self.fail('unexpected module check')

    def test_discovery_rechecks_lock_acceptance_and_provider_removal(self):
        original, = self.discover()
        self.assertTrue(accepts_linked(self.args, self.store))
        self.config(c='')
        with self.assertRaisesRegex(WholeProgram, 'E805'): self.discover()
        self.assertFalse(self.store.c_inputs)
        self.config()
        self.path.write_text(system().replace('1.2', '1.3'))
        with self.assertRaisesRegex(WholeProgram, 'E802'): self.discover()
        self.assertFalse(self.store.c_inputs)
        self.assertEqual(self.lock()[0], 0)
        edited, = self.discover()
        self.assertNotEqual(original.inputs.digests, edited.inputs.digests)
        self.path.unlink()
        self.assertEqual(self.lock()[0], 0)
        self.assertFalse(self.discover())
        self.assertFalse(accepts_linked(self.args, self.store))

    def test_permissions_and_default_store_still_require_the_ordinary_checker(self):
        self.store.manifest_inputs = False
        with self.assertRaisesRegex(WholeProgram, 'C interface'): self.discover()
        self.store.manifest_inputs = True
        self.config(rest='[permissions]\nproject = ["output"]\nlow = ["extern", "unsafe"]\n')
        with self.assertRaisesRegex(WholeProgram, 'C interface'): self.discover()

    def test_first_import_token_follows_source_order_even_through_a_diamond(self):
        worker = self.write('app/worker.crk', 'import "low:low"\npub fn value() -> i32 { return low.answer() }\n')
        self.entry.write_text('import worker.{value}\nimport "low:low"\nfn main() { print(value(), low.answer()) }\n')
        library, = self.discover()
        self.assertEqual(library.token.file, str(worker))


@unittest.skipUnless(LINKS, 'Linux with a supported native compiler')
class ManifestLink(Case):
    def test_repin_and_relink_unchanged_sources_and_keep_last_build_on_failure(self):
        entry = self.top / 'app/main.crk'
        out, fresh = self.top / 'app/out', self.top / 'app/fresh'
        lock = self.top / 'app/crank.lock'
        manifest = self.write('low/c-inputs.toml', file('low.o'))
        obj = self.top / 'low/low.o'
        options = ('--target', 'native', '--native-artifact', 'exe', '--build-facts')
        watch = Script(entry, out, [], *options, incremental=True)

        def provider(value):
            subprocess.run([CLANG, '-fPIC', '-x', 'c', '-c', '-', '-o', obj],
                           input=f'int low_answer(void) {{ return {value}; }}\n', text=True, check=True, timeout=60)

        def save(number, expected, error=None):
            changed = set(watch.files.changed(read=True))
            if number > 1: self.assertTrue(changed)
            watch.round(number, changed)
            report = watch.rounds[-1]
            self.assertEqual((report.status, report.incremental), (int(error is not None), not error), report.errors)
            self.assertEqual(printed(out), [str(expected)])
            if error:
                self.assertIn(error, report.errors)
                return
            facts = json.loads((out / 'build.json').read_text())
            self.assertEqual(facts['lock_sha256'], hashlib.sha256(lock.read_bytes()).hexdigest())
            self.assertEqual(facts['c_inputs'][0]['sha256'], digest_file(obj))
            self.assertIn(str(manifest), watch.files.held)
            self.assertIn(str(obj), watch.files.held)

        provider(41)
        self.assertEqual(self.lock()[0], 0)
        save(1, 41)
        store = watch.store
        provider(42)
        self.assertEqual(self.lock()[0], 0)
        save(2, 42)
        self.assertIs(watch.store, store)
        self.assertFalse(store.rechecked)
        before = {name: digest_file(out / name) for name in (PROGRAM, 'build.json', 'module.native.json')}
        provider(43)
        save(3, 42, 'E802')
        self.assertEqual(before, {name: digest_file(out / name) for name in before})
        self.assertEqual(self.lock()[0], 0)
        save(4, 43)
        status, _, errors = ordinary('build', *options, '-o', fresh, entry)
        self.assertEqual(status, 0, errors)
        self.assertEqual(printed(out), printed(fresh))
        for name in ('module.imports.h', 'module.c', 'module.h', 'module.json'):
            self.assertEqual((out / name).read_bytes(), (fresh / name).read_bytes(), name)
