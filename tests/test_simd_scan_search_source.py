"""Fresh frontend checks for isolated search copies. No native build or timings."""
import hashlib
from pathlib import Path
import tempfile
import unittest

from crank_lang.frontend.lockfile import lock_command
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower
from tools.bench import simd_scan_search_source as trial


class SearchApplicationSources(unittest.TestCase):
    def test_only_the_selected_search_operation_changes_in_the_application(self):
        original = (trial.APP / "matching/find.crk").read_bytes()
        original_lock = (trial.APP / "crank.lock").read_bytes()
        with tempfile.TemporaryDirectory() as work:
            projects = trial.prepare(Path(work))
            self.assertEqual(tuple(projects), ("scalar", "word", "simd128", "simd256", "grouped256", "logical64",
                                               "mask128", "mask256", "mask_grouped256", "mask_logical64",
                                               "find16", "find32"))
            counters = set()
            scalar = (projects["scalar"].parent / "matching/find.crk").read_bytes().replace(b"\r\n", b"\n")
            for arm, source in projects.items():
                with self.subTest(arm=arm):
                    self.assertEqual(source, Path(work).resolve() / arm / "applications/search/main.crk")
                    folder = source.parent
                    for name in ("crank.toml", "main.crk", "options.crk", "matching/wildcard.crk"):
                        self.assertEqual((folder / name).read_bytes(), (trial.APP / name).read_bytes())
                    scanner = folder / "matching/scanner.crk"
                    text = (folder / "matching/find.crk").read_bytes()
                    counters.add(text)
                    if arm == "simd256":
                        self.assertFalse(scanner.exists())
                        self.assertEqual(text, original)
                        self.assertEqual((folder / "crank.lock").read_text(), (trial.APP / "crank.lock").read_text())
                    elif arm in trial.FILTERS:
                        self.assertTrue(scanner.read_bytes().endswith(trial.SOURCE.read_bytes()))
                        before, after = original.split(b"    mut at = from")
                        changed = text.replace(b'import "matching:scanner"\n', b"").replace(
                            b'import "matching:scanner"\r\n', b"")
                        self.assertTrue(changed.startswith(before))
                        self.assertTrue(changed.endswith(after))
                        self.assertIn(f"scanner.first_blocks({trial.FILTERS[arm]}, text, wanted, from)".encode(), changed)
                    elif arm == "scalar":
                        self.assertFalse(scanner.exists())
                        self.assertIn(trial.SCALAR.encode(), scalar)
                        # matching/find.crk pin from the #579 search lock.
                        self.assertEqual(hashlib.sha256(scalar).hexdigest(),
                                         "95e684a46931958b609a8077769c0f0a58663ce1d46f8cf0c5642e3024c7d8b7")
                    else:
                        self.assertTrue(scanner.read_bytes().endswith(trial.SOURCE.read_bytes()))
                        before, after = scalar.split(trial.SCALAR.encode())
                        changed = text.replace(b"\r\n", b"\n").replace(b'import "matching:scanner"\n', b"")
                        self.assertTrue(changed.startswith(before))
                        self.assertTrue(changed.endswith(after))
                        counter = changed[len(before):-len(after)]
                        self.assertIn(b"scanner." + trial.CALLS[arm].encode(), counter)
                    self.assertEqual(lock_command(folder, check=True, out=lambda _: None), 0)
                    _, checker, diagnostics, _ = compile_path(source)
                    self.assertEqual(list(diagnostics), [])
                    lower(checker)  # Includes the manifest permission check.
            self.assertEqual(len(counters), len(trial.ARMS) + len(trial.FILTERS))
            with self.assertRaises(FileExistsError):
                trial.prepare(Path(work))
        self.assertEqual((trial.APP / "crank.lock").read_bytes(), original_lock)
        self.assertEqual((trial.APP / "matching/find.crk").read_bytes(), original)

    def test_rejects_missing_or_ambiguous_splice_points(self):
        original = (trial.APP / "matching/find.crk").read_bytes()
        for source in (original + original, original.replace(b"return lines", b"return 0"),
                       original.replace(b'import "core:option"', b"")):
            with self.assertRaises(ValueError):
                trial.variant(source, "word")

    def test_filter_rejects_missing_or_ambiguous_search_cursor(self):
        original = (trial.APP / "matching/find.crk").read_bytes()
        for source in (original.replace(b"mut at = from", b"mut at = 0"), original + b"    mut at = from\n"):
            with self.assertRaisesRegex(ValueError, "cursor"):
                trial.variant(source, "find32")

    def test_preserves_line_endings_and_selects_direct_or_explicit_mask(self):
        for newline in (b"\n", b"\r\n"):
            source = (trial.APP / "matching/find.crk").read_bytes().replace(b"\r\n", b"\n").replace(b"\n", newline)
            for arm, name in (("simd128", "single(16, "), ("simd256", "single(32, "),
                              ("grouped256", "grouped("), ("logical64", "logical(")):
                mask = arm.replace("simd", "mask") if arm.startswith("simd") else "mask_" + arm
                for candidate, flag in ((arm, 0), (mask, 1)):
                    changed = trial.variant(source, candidate)
                    if candidate == "simd256":
                        self.assertEqual(changed, source)
                    else:
                        self.assertIn(f"scanner.{name}{flag}, text)".encode(), changed)
                    self.assertNotIn(b"\n", changed.replace(newline, b""))
