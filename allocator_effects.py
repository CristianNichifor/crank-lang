"""Fail-closed acceptance of checked allocation-free effect summaries.

This validates a supplied compiler summary, not completeness of effect analysis
or cleanup modeling. Callers must still inspect their reachable call graph and
allowed intrinsics independently.
"""


def require_allocation_free_effects(effect, *, function):
    if not isinstance(effect, dict) or effect.get('checked') is not True:
        raise ValueError('Unchecked allocator effect: ' + function)
    if 'unknown_foreign' in effect:
        raise ValueError('Unknown foreign allocation effects: ' + function)
    if set(effect) != {'checked', 'allocates_from', 'constructs'}:
        raise ValueError('Unknown allocator effect schema: ' + function)
    if any(not isinstance(effect[field], list) or effect[field]
           for field in ('allocates_from', 'constructs')):
        raise ValueError('Allocating read-kernel function: ' + function)
