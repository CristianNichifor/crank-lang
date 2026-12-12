"""Adversarial summaries for the shared allocation-free acceptance boundary."""
import copy
import unittest

from crank_lang.semantics.allocator_effects import require_allocation_free_effects


def empty_effect():
    return {'checked': True, 'allocates_from': [], 'constructs': []}


class AllocationFreeEffectsTests(unittest.TestCase):
    def test_checked_empty_summary_is_accepted_without_mutation(self):
        effect = empty_effect()
        before = copy.deepcopy(effect)
        require_allocation_free_effects(effect, function='read')
        self.assertEqual(effect, before)

    def test_unknown_effect_fields_fail_closed_even_when_false_or_empty(self):
        for field in ('unknown_foreign', 'unknown_native_provider', 'future_effect'):
            for value in (True, False, None, [], {}):
                with self.subTest(field=field, value=value):
                    with self.assertRaisesRegex(ValueError, 'read'):
                        require_allocation_free_effects(
                            {**empty_effect(), field: value}, function='read')

    def test_unchecked_missing_and_malformed_summaries_are_rejected(self):
        invalid = [None, [], {}, True]
        invalid.extend({**empty_effect(), 'checked': value}
                       for value in (False, 1, None, 'true'))
        for field in ('checked', 'allocates_from', 'constructs'):
            effect = empty_effect()
            del effect[field]
            invalid.append(effect)
        for field in ('allocates_from', 'constructs'):
            for value in (None, {}, (), False, '', ['allocation']):
                invalid.append({**empty_effect(), field: value})
        for effect in invalid:
            with self.subTest(effect=effect):
                with self.assertRaisesRegex(ValueError, 'read'):
                    require_allocation_free_effects(effect, function='read')
