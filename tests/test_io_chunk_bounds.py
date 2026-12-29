"""Portable fixed-storage streaming checks alongside the native process measurements."""

from dataclasses import replace
from pathlib import Path
import unittest

from crank_lang.backends.shared.resource_profile import prepare_freestanding
from tools.checks.conformance import checked


class ChunkBoundsTests(unittest.TestCase):
    def test_tenfold_fixture_and_its_callbacks_need_no_allocator(self):
        ir = checked(Path(__file__).parent / "pass" / "io-chunks.crk")
        # The corpus driver prints its result. Start at the Crank tests instead
        # and check the entire reachable graph, including both callbacks and
        # the specialized short writer. Balanced allocation/free would also fail.
        functions = dict(ir.functions)
        del functions["main"]
        _, report = prepare_freestanding(replace(ir, functions=functions))
        self.assertIn("check_bounds", report["reachable_functions"])
        self.assertIn("transfer", report["reachable_functions"])
