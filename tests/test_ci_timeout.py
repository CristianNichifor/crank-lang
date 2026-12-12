import os
import unittest
from unittest.mock import patch
from tools.checks.conformance import unit_test_timeout

class UnitTimeoutTests(unittest.TestCase):
    def test_default_and_ci_override(self):
        with patch.dict(os.environ,{},clear=True): self.assertEqual(unit_test_timeout(),600)
        with patch.dict(os.environ,{'UNI_UNIT_TEST_TIMEOUT_SECONDS':'1800'}): self.assertEqual(unit_test_timeout(),1800)

    def test_reject_invalid_limits(self):
        for value in ('','0','59','3601','-1','1.5','nan'):
            with self.subTest(value=value), patch.dict(os.environ,{'UNI_UNIT_TEST_TIMEOUT_SECONDS':value}):
                with self.assertRaisesRegex(ValueError,'60 to 3600'):unit_test_timeout()
