"""Reborrow captured references in the generated view programs."""
import tempfile
import unittest

from tools.checks import batches, stale_views


class CapturedReferences(unittest.TestCase):
    def test_only_a_capture_needs_an_explicit_reborrow(self):
        alias = ('let', 'q2', ('var', 'q1'))
        self.assertEqual(stale_views.line(alias).strip(), 'let q2 = q1')
        body = [alias, ('let', 'q3', ('var', 'q2')), ('let', 'v4', ('var', 'v1'))]
        closure = stale_views.line(('closure', None, body, 5))
        self.assertIn('fn [ref q1, copy v1]', closure)
        self.assertIn('let q2 = ref q1', closure)
        self.assertIn('let q3 = q2', closure)
        self.assertIn('let v4 = v1', closure)

    def test_night_19_reaches_the_intended_borrow_checks(self):
        # Permit a later improvement to the first conservative borrow refusal.
        # The final two must still fail after the closure has been checked.
        cases = [(19000534, 0, 'safe, refused E172'),
                 (19000626, 0, 'safe, accepted'),
                 (19000730, 4, 'safe, accepted'),
                 (19000802, 6, 'unsafe, refused E172'),
                 (19001076, 1, 'unsafe, refused E172')]
        with tempfile.TemporaryDirectory() as work:
            for seed, index, expected in cases:
                with self.subTest(seed=seed):
                    case = stale_views.cases_of(seed)[index]
                    self.assertRegex(case.text, r'let q\d+ = ref q\d+\b')
                    result = batches.fault(stale_views.PRELUDE, case, work, ('interpreter',))
                    if seed == 19000534:
                        self.assertIn(result, [(expected, None), ('safe, accepted', None)])
                    else:
                        self.assertEqual(result, (expected, None))
