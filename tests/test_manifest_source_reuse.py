"""Repeated private edits skip duplicate identity work and still see every change."""
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from crank_lang.incremental import incremental_functions as reuse
from crank_lang.incremental import semantic_dependencies as dep

ROOT = Path(__file__).resolve().parents[1]


class SourceObservationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.entry, self.store = self.root / "main.crk", self.root / "store.crk"
        self.entry.write_bytes(b"import store.{get}\nfn main() -> i32 { return get() }\n")
        self.store.write_bytes(b"pub fn get() -> i32 { return 1 }\n")
        self.loader = dep._RecordingLoader()
        self.loader.load(self.entry)

    def manifest(self):
        return dep._manifest_for_loader(self.loader, str(self.entry), str(self.entry), None,
                                        _check_compiler=False)

    def test_the_second_manifest_reads_each_source_and_hashes_none(self):
        before = self.manifest()
        self.assertEqual(len(self.loader._source_observations), len(self.loader.sources))
        read, real = [], Path.read_bytes

        def reading(path):
            read.append(str(path))
            return real(path)
        with patch.object(Path, "read_bytes", reading), \
             patch.object(dep, "_digest", wraps=dep._digest) as digest:
            after = self.manifest()
        self.assertEqual(after, before)
        digest.assert_not_called()
        for path in self.loader.sources:
            self.assertIn(path, read)
        # Nothing is kept past the pair, and a later manifest is computed again.
        self.assertEqual(self.loader._source_observations, {})
        self.assertEqual(self.manifest(), before)

    def test_a_same_size_edit_between_the_manifests_is_rejected(self):
        self.manifest()
        self.store.write_bytes(self.store.read_bytes().replace(b"return 1", b"return 2"))
        with self.assertRaisesRegex(dep.DependencyChanged, "Source changed"):
            self.manifest()

    def test_changed_bytes_with_equal_text_give_another_identity(self):
        before = self.manifest()
        self.store.write_bytes(self.store.read_bytes().replace(b"\n", b"\r\n"))
        after = self.manifest()
        self.assertNotEqual(after, before)
        old, new = ({Path(s.path).name: s for s in m.sources}["store.crk"] for m in (before, after))
        self.assertNotEqual(new.bytes_sha256, old.bytes_sha256)
        self.assertEqual(new.text_sha256, old.text_sha256)

    def test_held_bytes_do_not_vouch_for_another_text(self):
        self.manifest()
        self.loader.sources[str(self.store)] += "// not what was read\n"
        with self.assertRaisesRegex(dep.DependencyChanged, "Source changed"):
            self.manifest()


class AuthorizationTests(unittest.TestCase):
    def test_only_a_recorded_root_is_keyed_and_its_key_is_still_checked(self):
        transaction = reuse._Transaction({})
        root, other = object(), object()
        key = (("id", ()), "f")
        transaction._authorized_roots[id(root)] = key
        transaction.reused.add(key[0])
        with patch.object(reuse, "_key", return_value=key) as keyed:
            self.assertFalse(transaction._authorized(other))
            keyed.assert_not_called()
            self.assertTrue(transaction._authorized(root))
            keyed.return_value = (key[0], "renamed")
            self.assertFalse(transaction._authorized(root))
            keyed.return_value = None
            self.assertFalse(transaction._authorized(root))
            keyed.return_value = key
            transaction.reused.clear()
            self.assertFalse(transaction._authorized(root))


class SessionTests(unittest.TestCase):
    def test_edits_a_failure_and_reversions_equal_fresh_compilation(self):
        body = r'''
            from pathlib import Path
            from crank_lang.backends.c.backend import CBackend
            from crank_lang.frontend.frontend import Fault
            from crank_lang.frontend.modules import ModuleLoader
            from crank_lang.incremental.incremental_functions import FunctionReuseSession
            from crank_lang.interpreter.runtime import Interpreter
            from crank_lang.ir.ir import lower

            root = Path(__file__).parent
            entry, store = root / 'main.crk', root / 'store.crk'
            entry.write_text('import store.{get, keep}\n'
                             'fn main() -> i32 { return get(3) + keep(4) }\n')
            text = ('fn slot(x: i32) -> i32 { return x + %s }\n'
                    'pub fn get(x: i32) -> i32 { return slot(x) }\n'
                    'pub fn keep(x: i32) -> i32 { let n = x + 2 return n }\n')
            session = FunctionReuseSession()
            hits = []
            for value in ('1', '5', '1', 'missing', '5', '1', '1'):
                store.write_text(text % value)
                if value == 'missing':
                    try:
                        session.compile(entry)
                    except Fault:
                        continue
                    raise AssertionError('an invalid edit was accepted')
                result = session.compile(entry)
                _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(entry)
                assert not diagnostics, diagnostics
                fresh = lower(checker, stable_bindings=True)
                assert CBackend(result.ir).generate() == CBackend(fresh).generate(), value
                assert Interpreter(result.ir).run('main') == 9 + int(value), value
                hits.append(result.lowered_body_hits)
            assert hits[0] == 0 and all(hits[1:]), hits
        '''
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "client.py"
            script.write_text(textwrap.dedent(body))
            result = subprocess.run(
                [sys.executable, "-I", "-S",
                 str(ROOT / "crank_lang/incremental/compiler_bootstrap.py"), str(script)],
                capture_output=True, text=True, timeout=90)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
