"""Work done by the incremental fragment recorder, with synthetic cache entries."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.backends.c.emission_fragments import _Body, _Fragment
from crank_lang.incremental import module_c


class CountedFragments(dict):
    key_walks = dependency_walks = 0

    def __iter__(self):
        self.key_walks += 1
        return super().__iter__()

    def values(self):
        self.dependency_walks += 1
        return super().values()


class FragmentIndexTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(module_c.REASONS))
        held = module_c.KeptC()
        self.body = _Body("placeholder", frozenset())
        self.pair = ("target", 2)
        self.fragments = held.fragments = CountedFragments({
            ("caller", "sig", 1): _Fragment(self.body, (self.pair,), (), ()),
        })
        self.recorder = module_c._Recorder(SimpleNamespace(ir=None), held, None)
        self.recorder.environment = ()
        self.recorder.changed = False
        self.recorder._digests.update(caller=(1, False), target=(2, False))
        self.recorder._functions = module_c._Functions({})
        self.recorder._spellings = SimpleNamespace(used={})
        self.fn = SimpleNamespace(value="caller", token=SimpleNamespace(file="test"))

    def test_a_hit_checks_dependencies_without_building_either_index(self):
        self.assertIs(self.recorder.lookup(self.fn, "sig"), self.body)
        self.assertEqual(self.recorder.hits, 1)
        self.assertEqual((self.fragments.key_walks, self.fragments.dependency_walks), (0, 0))

    def test_misses_share_indexes_and_kept_pairs(self):
        for signature in ("new", "another"):
            self.assertIsNone(self.recorder.lookup(self.fn, signature))
            self.assertEqual(self.recorder.reason, "its signature changed")
            self.recorder._functions.read["target"] = None
            self.recorder.capture(self.body)
            fragment = self.recorder.staged["caller", signature, 1]
            self.assertIs(fragment.dependencies[0], self.pair)
        self.assertEqual((self.fragments.key_walks, self.fragments.dependency_walks), (1, 1))

    def test_a_changed_environment_does_not_index_discarded_fragments(self):
        self.recorder.changed = True
        self.recorder.previous = {}
        self.assertIsNone(self.recorder.lookup(self.fn, "sig"))
        self.assertEqual(self.recorder.reason, "a fact of the program changed")
        self.recorder._functions.read["target"] = None
        self.recorder.capture(self.body)
        self.assertEqual(self.recorder.staged["caller", "sig", 1].dependencies, (self.pair,))
        self.assertEqual((self.fragments.key_walks, self.fragments.dependency_walks), (0, 0))
