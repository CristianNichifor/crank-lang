"""Header identity on each watch save without invoking a compiler."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.backends.c import native_build as native
from tools.bench import benchmark_build_watch as bench


class NativeDependencyIdentityTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.header = self.root / "current.h"
        self.header.write_bytes(b"current")

    def test_digest_matches_original_for_mixed_sizes_and_spelling(self):
        names = ["empty.h", "other file.h", str(self.root / "large.h"), "current.h"]
        for name, data in zip(names, [b"", b"small", b"0123" * 32769, b"end"], strict=True):
            (self.root / name).write_bytes(data)
        self.assertEqual(native._header_digests(self.root, names),
                         [(name, native.digest_file(self.root / name)) for name in names])

    def test_every_round_rediscovers_and_hashes_same_stamp_headers(self):
        old = self.root / "old.h"
        old.write_bytes(b"original")
        alternate = self.root / "new.h"
        alternate.write_bytes(b"other")
        scan = SimpleNamespace(stdout="native: current.h old.h old.h\n")
        changed = SimpleNamespace(stdout="native: new.h current.h\n")
        with patch.object(native, "run", side_effect=[scan, scan, changed, changed]) as run:
            first = native.dependency_identity(["cc"], self.header)
            stamp = old.stat()
            old.write_bytes(b"replaced")
            os.utime(old, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            second = native.dependency_identity(["cc"], self.header)
            self.assertEqual(first[0], second[0])
            self.assertNotEqual(first[1], second[1])
            self.assertEqual(second[1], ("old.h", native.digest_file(old)))
            third = native.dependency_identity(["cc"], self.header)
            self.assertEqual(third, [first[0], ("new.h", native.digest_file(alternate))])
            alternate.unlink()
            with self.assertRaises(FileNotFoundError):
                native.dependency_identity(["cc"], self.header)
            self.assertEqual(run.call_count, 4)
            self.assertEqual(run.call_args.kwargs["cwd"], self.root)

    def test_make_rules_keep_order_deduplication_and_quoting(self):
        plain = "native: z.h " + chr(92) + "\n  a.h a.h b.h\n"
        with patch.object(native.re, "findall", side_effect=AssertionError):
            self.assertEqual(native.rule_prerequisites(plain, []), ["a.h", "b.h", "z.h"])
        self.assertEqual(native.rule_prerequisites(r"native: my\ header.h a$$b.h c\#d.h", []),
                         ["a$b.h", "c#d.h", "my header.h"])

    def test_separate_native_profile_accounts_for_scan_and_digest(self):
        def sample(number):
            return native.dependency_identity(["cc"], self.header), {}
        arm = SimpleNamespace(sample=sample, watch=SimpleNamespace(install=None))
        with patch.object(native, "run", return_value=SimpleNamespace(stdout="native: current.h\n")):
            answer, stats = bench.profile_save(arm, 1)
        self.assertEqual(answer, [("current.h", native.digest_file(self.header))])
        stages = stats["stages"]
        for name in ("dependency_identity", "_dependency_scan", "_header_digests"):
            self.assertEqual(stages[name]["calls"], 1)
        self.assertGreaterEqual(stages["dependency_identity"]["inclusive_ns"],
                                stages["_dependency_scan"]["inclusive_ns"] + stages["_header_digests"]["inclusive_ns"])
