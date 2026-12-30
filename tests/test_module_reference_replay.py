"""Count reference lookups on private edits without running the C emitter."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import referenced_names
from crank_lang.backends.c.emission_fragments import _Body, _Fragment
from crank_lang.incremental import module_c


class Counted(dict):
    probes = 0

    def get(self, *args):
        self.probes += 1
        return super().get(*args)

    def __contains__(self, key):
        self.probes += 1
        return super().__contains__(key)

    def __getitem__(self, key):
        self.probes += 1
        return super().__getitem__(key)


class ReferenceReplayTests(unittest.TestCase):
    def setUp(self):
        self.store = SimpleNamespace(sources={}, keep_lowered=SimpleNamespace())
        self.emission = module_c.Emission(self.store, SimpleNamespace(functions={}))
        self.held = self.emission.held
        self.held.named = {"read": "original", "keep": "constant"}
        self.held.names = Counted()
        self.recorder = module_c._Recorder(SimpleNamespace(ir=None), self.held, None)
        self.recorder.environment = ()
        self.recorder.reused = Counted()
        self.texts = {}
        self.emission.transaction.fragments = self.recorder
        self.scanned = []

    def stage(self, text, *, hit=True, packed=False):
        key = ("fn", "sig", len(self.recorder.staged))
        self.texts[key] = text
        body = _Body(module_c.packed(text) if packed else text, frozenset())
        self.recorder.staged[key] = _Fragment(body, (), (), ())
        if hit:
            self.recorder.reused[key] = text
            self.held.names[key] = frozenset(referenced_names(text, self.held.named))
        return key

    def request(self, named):
        def scan(text):
            self.scanned.append(text)
            return referenced_names(text, named)

        read = self.emission._references(named, scan)
        expected = {}
        for key, text in self.texts.items():
            expected[key] = referenced_names(text, named)
            self.assertEqual(read(text), expected[key])
        for text in self.recorder.support:
            self.assertEqual(read(text), referenced_names(text, named))
        self.emission._publish(self.recorder)
        self.assertEqual(self.store.keep_lowered.c.names, expected)

    def test_one_name_probe_per_hit_and_no_second_text_lookup_for_plain_bodies(self):
        # The KV profile reused 175 of 177 bodies. Include both empty and
        # nonempty answers, plus two rewritten bodies with unchanged keys.
        for n in range(175):
            self.stage(f"read({n});" if n % 2 else f"return {n};")
        for text in ("keep();", "read();"):
            key = self.stage(text, hit=False)
            self.held.names[key] = frozenset({"stale"})
        with patch.object(module_c, "PACK", True):
            self.request(dict(self.held.named))
        self.assertEqual(self.scanned, ["keep();", "read();"])
        self.assertEqual(self.held.names.probes, 175)
        self.assertEqual(self.recorder.reused.probes, 177)  # one packing decision per body

    def test_new_instrumented_text_is_plain_and_has_no_reuse_entry(self):
        class Instrumented(str):
            pass

        self.stage(Instrumented("read();"), hit=False)
        self.request(dict(self.held.named))
        self.assertEqual(self.scanned, ["read();"])
        self.assertEqual(self.recorder.reused.probes, 0)

    def test_missing_answers_packed_bodies_and_changes_match_fresh_scans(self):
        with patch.object(module_c, "PACK", True), patch.object(module_c, "PLAIN_BYTES", 0):
            self.stage("read();", packed=True)
            self.stage("keep();", packed=True)
            self.stage("added();")
            del self.held.names[self.stage("missing();")]
            self.held.support = {"keep(1);": frozenset({"constant"}), "read(1);": frozenset({"original"})}
            self.recorder.support = tuple(self.held.support)
            self.request({"keep": "constant", "read": "changed", "added": "new"})
            self.assertEqual(self.scanned, ["read();", "added();", "missing();", "read(1);"])
            self.assertEqual(self.held.names.probes, 4)
            self.assertEqual(self.recorder.reused.probes, 2 + 2)
            for key, fragment in self.store.keep_lowered.c.fragments.items():
                self.assertIs(type(fragment.body.text), bytes)
                self.assertEqual(module_c.unpacked(fragment.body.text), self.texts[key])
