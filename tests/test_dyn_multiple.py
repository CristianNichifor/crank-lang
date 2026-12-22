"""Simultaneous erased arguments must preserve the original loans."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from crank_lang.frontend.frontend import Fault
from tools.checks.conformance import checked


SOURCE = (Path(__file__).parent / "pass/dyn-multiple.crk").read_text()


class MultipleDynTests(unittest.TestCase):
    def test_duplicates_and_aliases_do_not_survive_erasure(self):
        for rename, code in (
                ({"mut b)": "mut a)"}, "E171"),
                ({"let src": "mut src", "mut a)": "mut src)"}, "E171"),
                ({"relay(dyn": "let alias = mut a relay(dyn", "mut b)": "mut alias)"}, "E172"),
                ({"mut left, mut right)": "mut left, mut left)"}, "E171")):
            with self.subTest(rename=rename), TemporaryDirectory() as work:
                source = SOURCE
                for before, after in rename.items():
                    source = source.replace(before, after)
                path = Path(work) / "main.crk"
                path.write_text(source)
                with self.assertRaises(Fault) as failed:
                    checked(path)
                self.assertEqual(failed.exception.diagnostic.code, code)
