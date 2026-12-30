"""Warm joins compare copies only in files whose declarations were parsed again."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.incremental import program_join as join


class Counted(dict):
    probes = 0

    def __contains__(self, file):
        self.probes += 1
        return super().__contains__(file)


class CopyEditTests(unittest.TestCase):
    def test_single_edit_checks_one_key_in_a_wide_importer_and_the_reverse(self):
        place = (1, 1, 0)
        many = Counted({file: {place: file} for file in range(512)})
        one = {511: {place: 511}}
        self.assertFalse(join._copy_moved(many, one))
        self.assertEqual(many.probes, 1)
        self.assertFalse(join._copy_moved(one, many))
        self.assertEqual(many.probes, 2)
        one[511][place] = 0
        self.assertTrue(join._copy_moved(many, one))
        self.assertTrue(join._copy_moved(one, many))

    def test_whole_file_missing_place_and_unrelated_edits(self):
        place = (3, 5, 10)
        places = {"whole": None, "part": {place: 1}}
        self.assertFalse(join._copy_moved(places, {"other": {}}))
        self.assertTrue(join._copy_moved(places, {"whole": {}}))
        self.assertTrue(join._copy_moved(places, {"part": {}}))
        self.assertFalse(join._copy_moved(places, {"part": {place: 1, (4, 5, 20): 2}}))

    def test_unchanged_request_skips_copy_search_but_checks_entry_facts(self):
        keeping = join.Keeping()
        keeping.provenance = False
        keeping.under = {"a": (False, None), "b": (True, None)}
        store = SimpleNamespace(entry="a", modules={"a": object(), "b": object()}, parsed={})
        with patch.dict(join.COUNTS), patch.object(join, "_copy_moved") as compare:
            keeping.started(store)
            compare.assert_not_called()
        self.assertEqual(list(store.modules), ["a"])
        self.assertEqual(list(keeping.under), ["a"])
