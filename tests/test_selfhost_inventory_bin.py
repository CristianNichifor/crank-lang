"""Cross-check stock allocation independently of the self-hosted type checker."""
from pathlib import Path
import unittest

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
