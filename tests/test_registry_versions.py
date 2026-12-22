"""Registry version constraints operate on stable releases in numeric order."""
from itertools import permutations
import unittest

from crank_lang.tooling.versions import parse_version, satisfies, select_version


class RegistryVersions(unittest.TestCase):
    def test_numeric_order_is_independent_of_enumeration(self):
        for releases in permutations(["1.9.9", "1.10.0", "2.0.0", "1.10.3"]):
            self.assertEqual(select_version(iter(releases), "^1.9.0"), "1.10.3")
            self.assertEqual(select_version(releases, "*"), "2.0.0")
            self.assertEqual(select_version(releases, ">=1.9.0, < 1.10.3"), "1.10.0")

    def test_inclusive_and_exclusive_bounds(self):
        for spec in ("1.0.2", "=1.0.2", ">1.0.1, <=1.0.2", "<1.0.3, >=1.0.2"):
            with self.subTest(spec=spec):
                self.assertFalse(satisfies("1.0.1", spec))
                self.assertTrue(satisfies("1.0.2", spec))
                self.assertFalse(satisfies("1.0.3", spec))

    def test_caret_and_tilde(self):
        for spec, last, excluded in (
            ("^1.2.3", "1.9.9", "2.0.0"),
            ("^0.2.3", "0.2.99", "0.3.0"),
            ("^0.0.3", "0.0.3", "0.0.4"),
            ("^0.0.0", "0.0.0", "0.0.1"),
            ("~0.0.3", "0.0.99", "0.1.0"),
            ("~1.2.3", "1.2.99", "1.3.0"),
        ):
            with self.subTest(spec=spec):
                self.assertTrue(satisfies(spec[1:], spec))
                self.assertTrue(satisfies(last, spec))
                self.assertFalse(satisfies(excluded, spec))
        self.assertFalse(satisfies("1.2.2", "^1.2.3"))

    def test_reject_noncanonical_releases_even_after_a_match(self):
        for bad in (None, 1, "1.0", "1.2.3.4", "1.0.0-alpha", "v1.0.0", "1.0.0+build",
                    " 1.2.3", "1.0.0\n", "１.0.0", "-1.0.0", "1.02.0", "1.0.00",
                    "18446744073709551616.0.0", "1.0." + "9" * 5000):
            with self.subTest(bad=str(bad)[:40]), self.assertRaises(ValueError):
                select_version(["1.0.0", bad], "1.0.0")

    def test_validate_constraint_before_looking_for_releases(self):
        for bad in (None, "", "* , 1.0.0", ">=1.0.0,", "==1.0.0", "~1", "<1.2.3\n",
                    "1.0.0 || 2.0.0", "1.*", "1.2.3 2.0.0"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "constraint|invalid"):
                select_version([], bad)
        for empty in ("<0.0.0", "1.0.0,1.0.1", ">1.0.0,<1.0.1", "^1.0.0,>=2.0.0"):
            with self.subTest(empty=empty), self.assertRaisesRegex(ValueError, "empty"):
                select_version([], empty)
        for releases in ([], ["0.9.9"]):
            with self.assertRaisesRegex(ValueError, "no registry version matches"):
                select_version(releases, "1.0.0")

    def test_component_limits(self):
        top = (1 << 64) - 1
        self.assertEqual(parse_version(f"{top}.0.0"), (top, 0, 0))
        self.assertTrue(satisfies(f"{top}.{top}.{top}", f"^{top}.0.0"))
        self.assertFalse(satisfies("2.0.0", f"~1.{top}.0"))
        self.assertTrue(satisfies("2.0.0", f">1.{top}.{top}"))
        with self.assertRaisesRegex(ValueError, "empty"):
            satisfies("0.0.0", f">{top}.{top}.{top}")
