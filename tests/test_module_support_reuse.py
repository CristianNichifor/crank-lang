"""Synthetic support scans for repeated edits, without invoking the compiler."""
from sys import getsizeof
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.incremental import module_c
from crank_lang.support.compiler_profile import CompilerProfiler


class SupportReuseTests(unittest.TestCase):
    def setUp(self):
        self.store = SimpleNamespace(sources={}, keep_lowered=SimpleNamespace())

    def request(self, signatures, entry, target="first", environment=()):
        emission = module_c.Emission(self.store, SimpleNamespace(functions={}))
        recorder = module_c._Recorder(SimpleNamespace(ir=None), emission.held, None)
        recorder.environment = environment
        emission.transaction.fragments = recorder
        scanned = []

        def scan(text):
            scanned.append(text)
            return {target} if "x" in text else set()

        read = emission._references({"x": target}, scan)
        answers = [read(text) for text in ("r", "d", *signatures, entry)]
        recorder.keep_support("r", ["d"], signatures, entry)
        emission._publish(recorder)
        return scanned, answers

    def test_exact_signatures_and_entry_survive_only_while_current(self):
        self.assertEqual(self.request(["x()", "y()"], "x();")[0], ["r", "d", "x()", "y()", "x();"])
        scanned, answers = self.request(["x()", "y()"], "x();")
        self.assertEqual(scanned, [])
        self.assertEqual(answers, [set(), set(), {"first"}, set(), {"first"}])
        self.assertEqual(self.request(["x(int)"], "x();")[0], ["x(int)"])
        self.assertEqual(self.request(["x(int)", "y()"], "x(1);")[0], ["y()", "x(1);"])
        scanned, answers = self.request(["x(int)"], "x(1);", target="second")
        self.assertEqual(scanned, ["r", "d", "x(int)", "x(1);"])
        self.assertEqual(answers[-2:], [{"second"}, {"second"}])
        self.request(["x(int)"], "x(1);", target="second", environment=None)
        self.assertEqual(self.store.keep_lowered.c.support, {})

    def test_signatures_and_entry_share_the_existing_budget(self):
        limit = 3 * (getsizeof("r") + getsizeof(frozenset()))
        with patch.object(module_c, "SUPPORT_BYTES", limit):
            self.request(["a", "b"], "c")
            self.assertEqual(set(self.store.keep_lowered.c.support), {"r", "d", "a"})
            self.assertEqual(self.request(["a", "b"], "c")[0], ["b", "c"])

    def test_profile_splits_generation_without_adding_phase_events(self):
        profiler = CompilerProfiler()
        with patch("time.perf_counter_ns", side_effect=[1, 4, 9]):
            record = module_c._generation_timer(profiler)
            record("signatures")
            record("bodies")
        self.assertEqual(profiler.counters, {"C generation ns: signatures": 3, "C generation ns: bodies": 5})
        self.assertEqual(profiler.events, [])
