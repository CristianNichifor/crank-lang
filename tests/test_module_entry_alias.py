"""Fresh compilation parity when an unchanged entry name selects a new project."""
from pathlib import Path
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.incremental import module_c
from tools.bench.benchmark_semantic_session import compile_fresh_stable
from tools.bench.module_edit import ModuleEditSession


class ModuleEntryAliasTests(unittest.TestCase):
    def test_retarget_failure_repair_and_reversal(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        alias = root / "entry.crk"
        first, second = root / "first", root / "second"
        for project in (first, second):
            project.mkdir()
            (project / "main.crk").write_text("import worker.{value}\nfn main() { print(value()) }\n")
        (first / "worker.crk").write_text("pub fn value() -> i32 { return 1 }\n")
        other = second / "worker.crk"
        other.write_text("pub fn value() -> i32 { return missing }\n")
        try:
            alias.symlink_to(first / "main.crk")
        except OSError as error:
            self.skipTest(f"Cannot create an entry symlink: {error}")

        session = ModuleEditSession()
        self.addCleanup(session.close)

        def compare(project):
            result = session.compile(alias)
            self.assertIsNone(session.stats["fallback"])
            store = session.published()[0]
            self.assertEqual(store.entry, project / "main.crk")
            self.assertEqual(set(store.modules), {store.entry, project / "worker.crk"})
            self.assertIs(session.verify_ir(result.ir), result.ir)
            self.assertIsNone(module_c.difference(result, module_c.clean(store)))
            return result

        original = compare(first)
        compare(first)
        self.assertEqual(session.stats["reused"], 2)
        published = session.published()
        alias.unlink()
        alias.symlink_to(second / "main.crk")
        with self.assertRaises(Fault) as actual:
            session.compile(alias)
        with self.assertRaises(Fault) as expected:
            compile_fresh_stable(second / "main.crk")
        self.assertEqual(actual.exception.diagnostic, expected.exception.diagnostic)
        self.assertEqual(Path(actual.exception.diagnostic.token.file), other)
        for previous, current in zip(published, session.published(), strict=True):
            self.assertIs(current, previous)

        other.write_text("pub fn value() -> i32 { return 2 }\n")
        repaired = compare(second)
        self.assertEqual(session.stats["reused"], 0)
        self.assertNotEqual(original.source, repaired.source)
        alias.unlink()
        alias.symlink_to(first / "main.crk")
        self.assertIsNone(module_c.difference(original, compare(first)))
        self.assertEqual(session.stats["reused"], 0)
