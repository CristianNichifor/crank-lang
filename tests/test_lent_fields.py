"""tools/checks/lent_fields.py: fields lent as mut beside references, against a model that poisons references."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))
from crank_lang.semantics.origins import Origins  # noqa: E402
from tools.checks import batches, lent_fields  # noqa: E402


class LentFieldTests(unittest.TestCase):
    def test_a_seed_gives_the_same_cases_and_they_print_what_the_model_says(self):
        cases = lent_fields.cases_of(3)
        self.assertEqual(cases, lent_fields.cases_of(3))
        self.assertTrue(any(case.output is None for case in cases))
        counts, found = batches.examine(lent_fields.PRELUDE, cases, ('interpreter',), lent_fields.ALLOWED)
        self.assertGreater(counts['safe, accepted'], 0)
        self.assertEqual(found, [])

    def test_a_write_that_looks_at_no_live_view_is_found(self):
        cases = [case for seed in range(6) for case in lent_fields.cases_of(seed) if case.output is None]
        with patch.object(Origins, 'check_write', lambda *_: None), tempfile.TemporaryDirectory() as work:
            found = next((case for case in cases if 'after it was written: accepted' in (batches.fault(lent_fields.PRELUDE, case, work, (), lent_fields.ALLOWED)[1] or '')), None)
        self.assertIsNotNone(found)
        with tempfile.TemporaryDirectory() as work: self.assertIsNone(batches.fault(lent_fields.PRELUDE, found, work, (), lent_fields.ALLOWED)[1])


if __name__ == '__main__': unittest.main()
