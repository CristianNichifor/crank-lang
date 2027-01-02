"""Cross-check stock allocation independently of the self-hosted type checker."""
from pathlib import Path
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.interpreter.runtime import Cell, Interpreter
from tools.checks.conformance import checked


class InventoryBinTests(unittest.TestCase):
    def test_available_stock_and_inspection_hold(self):
        path = Path(__file__).with_name("fixtures") / "selfhost-semantic-inventory-bin.crk"
        program = checked(path)
        vm = Interpreter(program, limit=100_000)
        self.assertEqual(vm.run(), 0)
        stock = [8, 3, 6, 9]
        for inspected in (False, True):
            # Each eligible unit is a separate pick on the warehouse manifest.
            manifest = [i for i, count in enumerate(stock)
                        if i != 1 or inspected for _ in range(count)]
            for request in range(-1, sum(stock) + 2):
                for slot in range(-1, len(stock) + 1):
                    expected = -1
                    if 0 <= request <= len(manifest) and 0 <= slot < len(stock):
                        expected = stock[slot] - manifest[:request].count(slot)
                    with self.subTest(inspected=inspected, request=request, slot=slot):
                        result = vm.invoke(program.functions["remaining"], {
                            "request": Cell(request), "inspected": Cell(inspected), "bin": Cell(slot),
                        })
                        self.assertEqual(result, expected)

    def test_well_typed_array_access_can_still_fail_at_runtime(self):
        fixtures = Path(__file__).with_name("fixtures")
        for fixture, function, args in (
            ("runtime-bound", "outside", {}),
            ("flags", "flag", {"i": Cell(2), "ready": Cell(True)}),
        ):
            with self.subTest(fixture=fixture):
                program = checked(fixtures / f"selfhost-semantic-array-{fixture}.crk")
                with self.assertRaises(Fault) as trapped:
                    Interpreter(program, limit=1_000).invoke(program.functions[function], args)
                self.assertEqual(trapped.exception.diagnostic.code, "R004")
