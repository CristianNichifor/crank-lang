"""Shared membership for core:map.contains and core:set.contains."""
from pathlib import Path
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower
from tools.checks.conformance import checked
import test_collection_removal as removal

ROOT = Path(__file__).resolve().parents[1]
REJECTS = {
    # A removal is still refused while a borrowed key is in use.
    'collection-membership-map-remove-during-read.crk': 'E172',
    'collection-membership-set-remove-during-read.crk': 'E172',
    # The pre-migration spelling names the argument to edit.
    'collection-membership-map-explicit-mut.crk': 'E111',
    'collection-membership-set-explicit-mut.crk': 'E111',
    # Mutable iteration still lends the map against an exclusive call.
    'iteration-for-mut-map-lends-map.crk': 'E715',
}


def first_diagnostic(path):
    # Access faults are raised by the checker or while lowering.
    try:
        _, checker, diagnostics, _ = compile_path(path)
        if diagnostics: return diagnostics[0].code
        lower(checker)
    except Fault as error:
        return error.diagnostic.code
    return None


class CollectionMembershipTests(unittest.TestCase):
    execute = removal.CollectionRemovalTests.execute
    compare = removal.CollectionRemovalTests.compare

    def test_membership_coexists_with_held_reads_on_every_engine(self):
        # The fixture asserts an unchanged live-allocation count around the
        # queries and zero live allocations after each run.
        self.compare(checked(ROOT / 'tests/pass/collection-shared-membership.crk'), 31, pages=2)

    def test_exclusive_changes_and_old_spelling_are_rejected(self):
        for name, code in REJECTS.items():
            with self.subTest(name=name):
                path = ROOT / 'tests/reject' / name
                self.assertEqual(path.read_text().splitlines()[0], f'// expect: {code}')
                self.assertEqual(first_diagnostic(path), code)

    def test_membership_parameters_are_shared(self):
        for module, line in [('map', 'export fn contains(comptime V: Type, map: ref Map(V), key: []u8) -> bool {'),
                             ('set', 'export fn contains(set: ref Set, key: []u8) -> bool {')]:
            with self.subTest(module=module):
                self.assertIn(line, (ROOT / 'core' / f'{module}.crk').read_text().splitlines())


if __name__ == '__main__':
    unittest.main()
