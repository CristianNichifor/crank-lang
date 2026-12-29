"""Incremental digest setup on mock joined functions, without C emission."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.incremental import module_c


class CountedTable(dict):
    walks = 0

    def values(self):
        self.walks += 1
        return super().values()


class DigestIndexTests(unittest.TestCase):
    def setUp(self):
        self.fn = SimpleNamespace(value="read")
        self.functions = CountedTable(read=self.fn)
        self.held = module_c.KeptC()
        self.entry = (self.fn, (20, False), (b"original", False))
        self.held.digests = CountedTable({id(self.fn): self.entry})

    def test_unchanged_function_needs_no_secondary_indexes(self):
        contents = module_c._Contents({}, self.held, self.functions)
        self.assertEqual(contents.digest(self.fn), self.entry[1])
        self.assertEqual((self.functions.walks, self.held.digests.walks), (0, 0))

    def test_emitter_copy_and_relowered_function_keep_distinct_identities(self):
        relowered = self.functions["read"] = SimpleNamespace(value="read")
        copy = SimpleNamespace(value="read")
        self.functions["new"] = SimpleNamespace(value="new")
        contents = module_c._Contents({}, self.held, self.functions)
        with patch.object(module_c, "_declaration_content", side_effect=lambda fn: fn.value), \
                patch.object(module_c, "_content", return_value=self.entry[2]):
            self.assertEqual(contents.digest(copy), self.entry[2])
            self.assertEqual(self.held.digests.walks, 0)
            self.assertEqual(contents.digest(relowered), self.entry[1])
            contents.digest(self.functions["new"])
        self.assertEqual((self.functions.walks, self.held.digests.walks), (0, 1))
        self.assertEqual(self.held.digests, {id(self.fn): self.entry})
