"""Publication and fallback boundaries of the module benchmark worker."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.incremental import module_c, program_join
from tools.bench.module_edit import ModuleEditSession


class ModuleEditTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.entry = Path(directory.name) / "main.crk"
        self.entry.write_text("fn main() { print(1) }\n")
        self.session = ModuleEditSession()
        self.addCleanup(self.session.close)

    def test_failed_emission_does_not_publish_an_edit(self):
        original = self.session.emit(self.entry)
        before = self.session.published()
        store, modules, held = before
        digests = {key: tuple(row) for key, row in held.digests.items()}
        previous = modules[self.entry.resolve()]
        self.entry.write_text("fn main() { print(2) }\n")
        emit = module_c.emit

        def interrupted(*args, **kwargs):
            emit(*args, **kwargs)
            raise RuntimeError("interrupted after generating C")

        with patch.object(module_c, "emit", interrupted):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.session.emit(self.entry)
        for old, new in zip(before, self.session.published(), strict=True):
            self.assertIs(old, new)
        self.assertIs(store.modules[self.entry.resolve()], previous)
        self.assertEqual(digests, {key: tuple(row) for key, row in held.digests.items()})
        result = self.session.emit(self.entry)
        self.assertNotEqual(result.source, original.source)
        self.assertIsNone(module_c.difference(result, ModuleEditSession().emit(self.entry)))
        program_join.verify(self.session.published()[0])

    def test_unsupported_join_reports_fresh_fallback_and_preserves_cache(self):
        original = self.session.emit(self.entry)
        store = self.session.published()[0]
        with patch.object(program_join, "lowered_program", return_value=None):
            fallback = self.session.emit(self.entry)
        self.assertIsNone(module_c.difference(original, fallback))
        self.assertEqual(self.session.stats, {"checked": 0, "reused": 0,
                                              "fallback": "unsupported program join"})
        self.assertIs(self.session.published()[0], store)
        self.session.emit(self.entry)
        self.assertEqual(self.session.stats, {"checked": 0, "reused": 1, "fallback": None})
        self.session.close()
        self.assertEqual(self.session.published(), (None, None, None))
