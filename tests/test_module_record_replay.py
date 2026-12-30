"""One ordered record walk per C request for cleanup reachability and body replay."""
from types import SimpleNamespace
import unittest

from crank_lang.frontend.frontend import Node, Token
from crank_lang.incremental import module_c


class CountedRecords(dict):
    visits = 0

    def items(self):
        for item in super().items():
            self.visits += 1
            yield item


def record(name, drop="close"):
    return Node("type", Token("name", name, 0, 0, 1, 1), name, attrs={"drop": drop})


def recorder(records, held, contents):
    ir = SimpleNamespace(records=records, closure_environments={}, must_consume=(), must_close=(),
                         module_names={}, made_names={}, foreign_functions={}, native_providers={}, exports={})
    backend = SimpleNamespace(ir=ir, audit_ir=False, trap_reports=False, release_reports=False,
                              debug_lines=False, no_trap=False, memory_limit=None, provider_enabled=False,
                              task_file_pair_experiment=False)
    return module_c._Recorder(backend, held, contents)


class RecordReplayTests(unittest.TestCase):
    def setUp(self):
        self.held = module_c.KeptC()
        self.contents = module_c._Contents(None, self.held, {})

    def test_setup_and_fragment_facts_share_one_walk_on_a_private_edit(self):
        records = CountedRecords((str(i), record(str(i))) for i in range(128))
        self.held.records = module_c._record_entries(records, {})
        contents = module_c._Contents(None, self.held, {})
        records.visits = 0
        key = contents.cleanup_key(records)
        fragment = recorder(records, self.held, contents)
        facts = fragment._program_facts()
        self.assertIsNotNone(facts)
        self.assertEqual(contents.cleanup_key(records), key)
        self.assertEqual(records.visits, 128)
        self.assertIs(fragment.records, contents.records)

        # The independent setup and fragment walks used before sharing.
        records.visits = 0
        entries = module_c._record_entries(records, self.held.records)
        expected = module_c._content(tuple((name, entry[1]) for name, entry in entries.items()))
        self.assertEqual(key, expected[0])
        self.assertEqual(facts, recorder(records, self.held, None)._program_facts())
        self.assertEqual(records.visits, 256)

    def test_body_first_then_linkage_and_replacement_tables(self):
        a, b = record("A"), record("B")
        previous = None
        for items in [(a, b), (b, a), (b, record("A", "other")), (b,), (a, b)]:
            records = CountedRecords((r.value, r) for r in items)
            fragment = recorder(records, self.held, self.contents)
            facts = fragment._program_facts()
            key = self.contents.cleanup_key(records)
            self.assertEqual(records.visits, len(records))
            self.assertEqual(facts, recorder(records, self.held, None)._program_facts())
            entries = module_c._record_entries(records, {})
            self.assertEqual(key, module_c._content(tuple((n, e[1]) for n, e in entries.items()))[0])
            if previous:
                self.assertNotEqual(facts, previous[0])
                self.assertNotEqual(key, previous[1])
            previous = facts, key

    def test_uncacheable_table_never_receives_an_earlier_key(self):
        good = {"A": record("A")}
        bad = {"A": record("A")}
        bad["A"].children.append(bad["A"])
        key = self.contents.cleanup_key(good)
        self.assertIsNotNone(key)
        self.assertIsNone(self.contents.cleanup_key(bad))
        self.assertIsNone(recorder(bad, self.held, self.contents)._program_facts())
        self.assertEqual(self.contents.cleanup_key(good), key)

    def test_non_record_facts_remain_live(self):
        records = {"A": record("A")}
        fragment = recorder(records, self.held, self.contents)
        before = fragment._program_facts()
        fragment.backend.ir.must_close = ("A",)
        self.assertNotEqual(before, fragment._program_facts())
