"""Execute the standalone checker fixture and compare every departure cutoff."""
from pathlib import Path
import unittest

from crank_lang.interpreter.runtime import Cell, Interpreter
from tools.checks.conformance import checked


class RoutePlanTests(unittest.TestCase):
    def test_arrival_for_every_minute(self):
        path = Path(__file__).with_name("fixtures") / "selfhost-semantic-route-plan.crk"
        program = checked(path)
        vm = Interpreter(program, limit=100_000)
        self.assertEqual(vm.run(), 0)
        # Enumerate the service timetable independently of the Crank search.
        services = [(range(0, 60, 5), 16), (range(0, 41, 10), 12), ((0, 30, 45), 8)]
        for cutoff in range(-1, 61):
            arrivals = [time + duration for departures, duration in services
                        for time in departures if 0 <= cutoff <= time]
            with self.subTest(cutoff=cutoff):
                self.assertEqual(vm.invoke(program.functions["earliest"], {"after": Cell(cutoff)}),
                                 min(arrivals, default=-1))
