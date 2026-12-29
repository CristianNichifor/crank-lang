"""Manifest limits are validated on load and refreshed separately from program semantics."""
from pathlib import Path
import tempfile
import unittest

from crank_lang.frontend.budgets import load_budgets
from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import load_permissions
from crank_lang.frontend.permissions import parse_permissions


class BudgetManifestTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.config = self.root / "crank.toml"
        self.entry = self.root / "src" / "app.crk"
        self.entry.parent.mkdir()

    def test_optional_nearest_table(self):
        self.assertEqual(load_budgets(self.entry), {})
        limits = {"max-file-lines": 1000, "max-function-lines": 50,
                  "max-unsafe-blocks": 0, "max-retained-checks": 8}
        self.config.write_text("[budgets]\n" + "".join(f"{k} = {v}\n" for k, v in limits.items()))
        self.assertEqual(load_budgets(self.entry), limits)
        self.assertIsNone(load_permissions(self.entry))
        (self.entry.parent / "crank.toml").write_text("[build]\n")
        self.assertEqual(load_budgets(self.entry), {})

    def test_changed_limits_leave_permissions_identity_intact(self):
        def update(limit):
            self.config.write_text(f"[budgets]\nmax-file-lines = {limit}\n[permissions]\nproject = []\n")
            self.assertEqual(load_budgets(self.entry), {"max-file-lines": limit})
            return load_permissions(self.entry).identity
        self.assertEqual(update(1), update(2))

    def test_bad_limit_points_to_key_even_without_permissions(self):
        for value in ("true", "false", "-1", "3.0", '"1"', "[]", "{}"):
            with self.subTest(value=value):
                self.config.write_text(f"[budgets]\nmax-file-lines = 10\nmax-function-lines = {value}\n")
                for read in (load_permissions, load_budgets):
                    with self.assertRaisesRegex(Fault, "max-function-lines") as caught:
                        read(self.entry)
                    error = caught.exception.diagnostic
                    self.assertEqual((error.code, error.token.file, error.token.line),
                                     ("E414", str(self.config), 3))

    def test_invalid_overlay(self):
        for raw, error in ((b"budgets = false", "must be a table"),
                           (b"[budgets]\nmax-line = 1", "unknown key max-line"),
                           (b"[budget]", "unknown table budget")):
            with self.subTest(raw=raw), self.assertRaisesRegex(Fault, error):
                parse_permissions(self.entry, self.config, raw=raw)
