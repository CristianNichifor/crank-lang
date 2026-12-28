"""Small file-effect checks independent of the KV executables and workload generator."""
from pathlib import Path
import unittest
from unittest.mock import patch

from applications.kv import oracle


class StoreEffectsTests(unittest.TestCase):
    def test_absence_and_creation_are_distinct(self):
        for verb in ("list", "drop"):
            self.assertEqual(oracle.effects(None, b"", verb), (2, b"", None))
        self.assertEqual(oracle.effects(None, b"", "batch"), (0, b"", oracle.MAGIC))
        self.assertEqual(oracle.effects(oracle.MAGIC, b"", "list"), (0, b"", oracle.MAGIC))

    def test_existing_sample_replays_tombstones_without_rewriting_history(self):
        sample = Path(oracle.__file__).with_name("sample") / "plants.kv"
        image = sample.read_bytes()
        self.assertEqual(oracle.effects(image, b"", "list"), (0, b"rose\ntulip\n", image))
        script = b"get rose\ndelete iris\nget tulip"
        self.assertEqual(oracle.effects(image, script, "batch"), (1, b"white\nred, 40 cm\n", image))

    def test_updates_append_even_when_the_final_live_map_is_unchanged(self):
        original = oracle.store({b"a": b"1"})
        script = b"set a 1\nset a  x\x00 \nget a\ndelete a\ndelete a\nset a 1\nget a"
        expected = (original + oracle.record(b"a", b"1") + oracle.record(b"a", b" x\x00 ") +
                    oracle.record(b"a", deleted=True) + oracle.record(b"a", b"1"))
        self.assertEqual(oracle.effects(original, script, "batch"), (1, b" x\x00 \n1\n", expected))

    def test_failed_line_preserves_only_completed_operations(self):
        for bad in (b"list", b"get a\tb", b"get \xff", b"set b", b"", b"delete a b", b"get " + b"k" * 256):
            with self.subTest(bad=bad):
                script = b"set a 1\nget a\n" + bad + b"\nget a\nset b 2\n"
                self.assertEqual(oracle.effects(oracle.MAGIC, script, "batch"),
                                 (2, b"1\n", oracle.MAGIC + oracle.record(b"a", b"1")))

    def test_store_limit_refuses_a_whole_record_and_overrides_prior_miss(self):
        image = oracle.store({b"b": b""})
        with patch.object(oracle, "MAX_STORE", len(image)):
            result = oracle.effects(None, b"get a\nset b \nget b\ndelete b\nget b\n", "batch")
        self.assertEqual(result, (2, b"\n", image))

    def test_corrupt_initial_fixture_is_not_an_expected_program_result(self):
        image = oracle.store({b"a": b"v"})
        for bad in (b"", image[:-1], image[:-1] + b"x", oracle.MAGIC + b"short"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                oracle.effects(bad, b"", "batch")
