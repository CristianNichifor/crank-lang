import itertools
import unittest
from crank_lang.backends.shared.backend_access import plan_index, plan_range


def accepts(plan, **values):
    for check in plan.checks:
        left = values[check.left]
        right = values[check.right] if isinstance(check.right, str) else check.right
        if check.unsigned:
            # Model the C reinterpretation as u64; lengths stay below 2**63.
            assert 0 <= values['length'] < (1 << 63)
            left, right = left % (1 << 64), right % (1 << 64)
        invalid = {'<': left < right, '>': left > right, '>=': left >= right}[check.relation]
        if invalid:
            return False
    return True


class AccessPlanTests(unittest.TestCase):
    def test_index_contract_including_64_bit_boundaries(self):
        points = [-2, -1, 0, 1, 2, (1 << 63)-1]
        for index, length in itertools.product(points, [0, 1, 2, (1 << 63)-1]):
            self.assertEqual(accepts(plan_index(), index=index, length=length),
                             0 <= index < length)

    def test_range_contract_and_guard_order(self):
        points = [-2, -1, 0, 1, 2, (1 << 63)-1]
        for start, end, length in itertools.product(points, points, [0, 1, 2, (1 << 63)-1]):
            self.assertEqual(accepts(plan_range(), start=start, end=end, length=length),
                             0 <= start <= end <= length)
