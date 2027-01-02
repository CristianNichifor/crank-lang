"""Work done by the incremental fragment recorder, with synthetic cache entries."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import _BodySearch
from crank_lang.backends.c.emission_fragments import _Body, _Fragment, _MarkerFacts, _ObservedSpellings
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
        self.recorder._spellings = _ObservedSpellings({})
        self.fn = SimpleNamespace(value="caller", token=SimpleNamespace(file="test"))

    def test_capture_stages_one_complete_fragment_or_skips_whole_reads(self):
        class Once(dict):
            def __setitem__(self, key, value):
                if key in self: raise AssertionError("fragment staged twice")
                super().__setitem__(key, value)

        module_c.REASONS.clear()
        staged = self.recorder.staged = Once()
        self.assertIsNone(self.recorder.lookup(self.fn, "edited"))
        self.recorder._functions.read["target"] = None
        self.recorder._spellings.used["Box"] = None
        self.recorder.backend.uses_files = True
        body = self.recorder.capture(self.body)
        kept = staged["caller", "edited", 1]
        self.assertIs(kept.body, body)
        self.assertIsNotNone(body.markers)
        self.assertEqual((kept.dependencies, kept.types, kept.selections), ((self.pair,), ("Box",), ("uses_files",)))
        self.assertIsNone(self.recorder.lookup(self.fn, "whole"))
        self.recorder._functions.whole = True
        self.assertIsNone(self.recorder.capture(self.body))
        self.assertEqual(len(staged), 1)
        self.assertTrue(self.recorder.backend.uses_files)
        self.assertEqual(module_c.REASONS["read the whole of a table"], 1)

    def test_profile_only_times_decompression_for_packed_hits(self):
        self.recorder.clock = iter([1, 4, 6, 8, 11, 16, 20, 27]).__next__
        self.assertIs(self.recorder.lookup(self.fn, "sig"), self.body)
        with patch.object(module_c, "PACK", True):
            packed = _Body(module_c.packed("π"), frozenset())
        self.fragments["caller", "sig", 1] = _Fragment(packed, (self.pair,), (), ())
        self.assertEqual(self.recorder.lookup(self.fn, "sig").text, "π")
        self.assertIsNone(self.recorder.lookup(self.fn, "new"))
        self.assertEqual(self.recorder.validation_ns, 3 + 2 + 7)
        self.assertEqual(self.recorder.decompression_ns, 5)
        self.assertEqual(self.recorder.compressed_hits, 1)
        self.assertEqual(self.recorder.zstd_hits, int(module_c._zstd() is not None))
        self.assertEqual(self.recorder.packed_bytes, len(packed.text))

    def test_runtime_search_reuses_exact_matches_on_capture_and_hit(self):
        class CountedText(str):
            probes = 0

            def __contains__(self, value):
                self.probes += 1
                return super().__contains__(value)

        transaction = module_c._EmissionTransaction()
        transaction.fragments = self.recorder
        for marker in _BodySearch.markers:
            with self.subTest(marker=marker):
                text = CountedText("prefix" + marker + "suffix")
                self.assertIsNone(self.recorder.lookup(self.fn, marker))
                recorded = transaction.capture(self.fn, marker, text, ())
                self.fragments["caller", marker, 1] = self.recorder.staged["caller", marker, 1]
                hit = self.recorder.lookup(self.fn, marker)
                self.assertIs(hit, recorded)
                self.assertEqual(text.probes, 0)
                for body in (recorded, hit):
                    search = _BodySearch([])
                    search.append(text, body)
                    for query in search.markers:
                        self.assertEqual(search.has(query), query in str(text))
                    self.assertEqual(text.probes, len(search.markers))
                self.assertTrue(search.has("prefix"))  # new queries always fall back
                self.assertEqual(text.probes, len(search.markers) + 1)

    def test_directory_writers_keep_only_exact_text_facts_across_edits_and_undo(self):
        class CountedText(str):
            probes = 0

            def __contains__(self, value):
                self.probes += 1
                return super().__contains__(value)

        def fragment(call):
            return _Body(CountedText("uni_dir_" + call + "("), frozenset(), markers=_MarkerFacts())

        def writers(*parts):
            search = _BodySearch([])
            for name, text, body in parts:
                search.append(text, body)
            return search.directory_changes(SimpleNamespace(value=name) for name, _, _ in parts)

        create, read, rename = map(fragment, ("create", "open", "rename"))
        original = (("new", create.text, create), ("read", read.text, read), ("move", rename.text, rename))
        self.assertEqual(writers(*original), {"new", "move"})
        self.assertEqual([body.text.probes for body in (create, read, rename)], [1, 3, 3])
        # Changed text cannot inherit a positive or a negative answer.
        self.assertEqual(writers(("gone", "unrelated", create), ("added", "uni_dir_change(", read),
                                 ("plain", "uni_dir_create(", None), ("same", read.text, read),
                                 ("renamed", rename.text, rename)), {"added", "plain", "renamed"})
        self.assertEqual(writers(*original), {"new", "move"})
        self.assertEqual([body.text.probes for body in (create, read, rename)], [1, 3, 3])

    def test_listener_selection_reuses_probes_but_checks_new_wrappers(self):
        from crank_lang.backends.c.backend import CBackend, LISTEN_ABSENT, SERVE_ABSENT

        class CountedText(str):
            probes = 0

            def __contains__(self, value):
                self.probes += 1
                return super().__contains__(value)

        body = _Body(CountedText("no listener"), frozenset(), markers=_MarkerFacts())
        backend = object.__new__(CBackend)
        for wrapper, expected in (("", ""), ("uni_net_listen(", LISTEN_ABSENT),
                                  ("uni_net_serve_read(", LISTEN_ABSENT + SERVE_ABSENT), ("", "")):
            search = _BodySearch([])
            search.append(body.text, body)
            search.bodies.append(wrapper)
            self.assertEqual(backend.listener_runtime("grants", search, True), expected + "grants")
            self.assertEqual(body.text.probes, 2)

    def test_early_match_leaves_the_suffix_unknown_until_the_witness_disappears(self):
        marker = "uni_os_env("
        first, second = [_Body(marker + suffix, frozenset(), markers=_MarkerFacts()) for suffix in ("x", "y")]
        cold = _BodySearch([])
        for body in (first, second): cold.append(body.text, body)
        self.assertTrue(cold.has(marker))
        self.assertEqual(second.markers.known, 0)
        edited = _BodySearch([])
        edited.append(second.text, second)
        self.assertTrue(edited.has(marker))
        self.assertEqual(second.markers.present, edited.bits[marker])
        self.assertFalse(edited.has("uni_float("))
        self.assertEqual(second.markers.known, edited.bits[marker] | edited.bits["uni_float("])

    def test_runtime_search_handles_rewrites_misses_and_late_wrappers(self):
        bodies = []
        search = _BodySearch(bodies)
        bit = _BodySearch.bits["uni_os_env("]
        original = _Body("uni_os_env(", frozenset(), markers=_MarkerFacts(bit, bit))
        changed = _Body("uni_float(", frozenset(), markers=_MarkerFacts())
        search.append(changed.text, changed)
        search.append("uni_random_fill(", original)  # replaced after capture
        search.append("uni_file_read_cancel(", None)
        search.append("uni_enlarge(", _Body("uni_enlarge(", frozenset()))
        self.assertFalse(search.os_host())
        bodies.append("uni_os_args(")
        self.assertTrue(search.os_host())
        for marker in search.markers:
            self.assertEqual(search.has(marker), any(marker in text for text in bodies))

    def test_ordinary_and_parallel_bodies_share_one_list_until_a_marker_hit(self):
        from crank_lang.backends.c.parallel_emit import _Body as ParallelBody

        bodies = []
        search = _BodySearch(bodies)
        for text, body in (("uni_float(", None), ("uni_enlarge(", _Body("uni_enlarge(", frozenset())),
                           ("uni_os_env(", ParallelBody("uni_os_env("))):
            search.append(text, body)
        self.assertIs(search.unchecked, bodies)
        self.assertEqual(len(bodies), 3)
        indexed = _Body("uni_random_fill(", frozenset(), markers=_MarkerFacts())
        search.append(indexed.text, indexed)
        search.append("uni_stdin_read_cancel(", None)
        bodies.append("uni_os_args(")
        self.assertEqual(search.unchecked, [*bodies[:3], bodies[4]])
        for marker in search.markers:
            self.assertEqual(search.has(marker), any(marker in text for text in bodies))

    def test_runtime_and_definition_scans_require_exact_text_and_matching_references(self):
        store = SimpleNamespace(sources={}, keep_lowered=SimpleNamespace())
        runtime, definition = "void run() { call(); }", "typedef int number;"
        named = {"call": "first", "number": "int"}

        def request(runtime, definitions, named):
            emission = module_c.Emission(store, SimpleNamespace(functions={}))
            emission.transaction.fragments = self.recorder
            scanned = []

            def scan(text):
                scanned.append(text)
                return {value for word, value in named.items() if word in text}

            read = emission._references(named, scan)
            self.recorder.keep_support(runtime, definitions)
            answers = [read(text) for text in (runtime, *definitions, "body")]
            emission._publish(self.recorder)
            return scanned, answers

        self.assertEqual(request(runtime, [definition], named)[0], [runtime, definition, "body"])
        scanned, answers = request(runtime, [definition], dict(named))
        self.assertEqual(scanned, ["body"])
        self.assertEqual(answers, [{"first"}, {"int"}, set()])
        self.assertEqual(request(runtime + " ", [definition], named)[0], [runtime + " ", "body"])
        self.assertNotIn(runtime, store.keep_lowered.c.support)
        changed = dict(named, call="second")
        scanned, answers = request(runtime + " ", [definition], changed)
        self.assertEqual(scanned, [runtime + " ", "body"])
        self.assertEqual(answers, [{"second"}, {"int"}, set()])
        self.recorder.environment = None
        self.recorder.support = ()
        self.assertEqual(request(runtime + " ", [definition], changed)[0], [runtime + " ", definition, "body"])
        self.assertEqual(store.keep_lowered.c.support, {})

    def test_support_budget_skips_large_text_and_charges_repeated_definitions_once(self):
        import sys

        store = SimpleNamespace(sources={}, keep_lowered=SimpleNamespace())
        emission = module_c.Emission(store, SimpleNamespace(functions={}))
        names = frozenset({"name"})
        runtime = "large" * 1000
        self.recorder.keep_support(runtime, ["a", "a", "b", "c"])
        emission.transaction.staged_references = ({}, dict.fromkeys(self.recorder.support, names))
        limit = 2 * (sys.getsizeof("a") + sys.getsizeof(names))
        with patch.object(module_c, "SUPPORT_BYTES", limit):
            emission._publish(self.recorder)
        self.assertEqual(store.keep_lowered.c.support, {"a": names, "b": names})

    def test_pack_budget_preserves_indexed_and_unindexed_body_facts(self):
        import sys

        self.enterContext(patch.object(module_c, "PACK", True))
        store = SimpleNamespace(sources={}, keep_lowered=SimpleNamespace())
        emission = module_c.Emission(store, SimpleNamespace(functions={}))
        emission.transaction.staged_references = (None, {})
        for markers in (None, _MarkerFacts()):
            text = "uni_float("
            body = _Body(text, frozenset(), uses_network=True, markers=markers)
            key = ("caller", "sig", 1)
            self.recorder.staged[key] = _Fragment(body, (), (), ())
            self.recorder.reused[key] = text
            for extra in (-1, 0):
                with patch.object(module_c, "PLAIN_BYTES", sys.getsizeof(text) + extra):
                    emission._publish(self.recorder)
                saved = store.keep_lowered.c.fragments[key].body
                self.assertIs(type(saved.text), bytes if extra else str)
                self.assertEqual(module_c.unpacked(saved.text), text)
                self.assertIs(saved.markers, markers)
                self.assertTrue(saved.uses_network)

    def test_packed_hit_keeps_the_matches(self):
        self.enterContext(patch.object(module_c, "PACK", True))
        text = "uni_net_serve_write("
        bit = _BodySearch.bits["uni_net_serve"]
        body = _Body(module_c.packed(text), frozenset(), markers=_MarkerFacts(bit, bit))
        self.fragments["caller", "sig", 1] = _Fragment(body, (), (), ())
        hit = self.recorder.lookup(self.fn, "sig")
        self.assertEqual(hit.text, text)
        self.assertEqual(hit.markers, body.markers)

    def test_a_hit_checks_dependencies_without_building_either_index(self):
        with patch.object(self.recorder, "_digest", wraps=self.recorder._digest) as digest:
            self.assertIs(self.recorder.lookup(self.fn, "sig"), self.body)
            self.assertEqual([call.args[0] for call in digest.call_args_list], ["caller", "target"])
        self.assertEqual(self.recorder.reused, {("caller", "sig", 1): self.body.text})
        self.assertEqual(self.recorder.hits, 1)
        self.assertEqual((self.fragments.key_walks, self.fragments.dependency_walks), (0, 0))

    def test_first_request_uses_the_pending_key_and_skips_the_previous_index(self):
        self.fragments.clear()
        with patch.object(self.recorder, "_digest", wraps=self.recorder._digest) as digest:
            self.assertIsNone(self.recorder.lookup(self.fn, "sig"))
            digest.assert_called_once_with("caller")
        self.assertEqual(self.recorder.reason, "new, or not kept by the last request")
        self.assertEqual(self.fragments.key_walks, 0)
        self.recorder._functions.read["target"] = None
        self.recorder.capture(self.body)
        self.assertEqual(self.recorder.staged["caller", "sig", 1].dependencies, (self.pair,))
        self.assertEqual(self.recorder.reused, {})

    def test_signature_misses_share_the_key_index_and_unchanged_dependencies(self):
        for signature in ("new", "another"):
            self.assertIsNone(self.recorder.lookup(self.fn, signature))
            self.assertEqual(self.recorder.reason, "its signature changed")
            self.recorder._functions.read["target"] = None
            self.recorder.capture(self.body)
            fragment = self.recorder.staged["caller", signature, 1]
            self.assertIs(fragment.dependencies, self.fragments["caller", "sig", 1].dependencies)
        self.assertEqual((self.fragments.key_walks, self.fragments.dependency_walks), (1, 0))

    def test_recapture_replaces_changed_answers_and_skips_unrelated_dependencies(self):
        class CountedDependencies(tuple):
            walks = 0

            def __iter__(self):
                self.walks += 1
                return super().__iter__()

        unrelated = CountedDependencies((("other", 9),))
        self.fragments["other", "sig", 4] = _Fragment(self.body, unrelated, (), ())
        key = "caller", "sig", 1
        old = (self.pair, ("changed", 3), ("removed", 4))
        self.fragments[key] = _Fragment(self.body, old, (), ())
        self.recorder._digests.update(changed=(5, False), added=(6, False))
        self.assertIsNone(self.recorder.lookup(self.fn, "sig"))
        self.assertEqual(self.recorder.reason, "a function that it read changed")
        self.recorder._functions.read.update(dict.fromkeys(("added", "changed", "target")))
        self.recorder.capture(self.body)
        kept = self.recorder.staged[key].dependencies
        self.assertEqual(kept, (("added", 6), ("changed", 5), ("target", 2)))
        self.assertIs(kept[2], self.pair)
        self.assertIs(self.fragments[key].dependencies, old)
        self.assertEqual((self.fragments.key_walks, self.fragments.dependency_walks, unrelated.walks), (0, 0, 0))

        # A second caller reads the same newly introduced fact.
        second = SimpleNamespace(value="second", token=self.fn.token)
        self.recorder._digests["second"] = (7, False)
        self.assertIsNone(self.recorder.lookup(second, "new"))
        self.recorder._functions.read["added"] = None
        self.recorder.capture(self.body)
        self.assertIs(self.recorder.staged["second", "new", 7].dependencies[0], kept[0])
        self.assertEqual(unrelated.walks, 0)

    def test_a_changed_environment_does_not_index_discarded_fragments(self):
        self.recorder.changed = True
        self.recorder.previous = {}
        self.assertIsNone(self.recorder.lookup(self.fn, "sig"))
        self.assertEqual(self.recorder.reason, "a fact of the program changed")
        self.recorder._functions.read["target"] = None
        self.recorder.capture(self.body)
        self.assertEqual(self.recorder.staged["caller", "sig", 1].dependencies, (self.pair,))
        self.assertEqual((self.fragments.key_walks, self.fragments.dependency_walks), (0, 0))

    def test_hits_replay_only_missing_types_but_a_new_body_records_every_type(self):
        calls = []
        spellings = self.recorder._spellings
        spellings["known"] = "known"

        def request(name):
            calls.append(name)
            if spellings.get(name) is None:
                spellings[name] = name
                if name == "outer": request("nested")

        self.recorder.backend.ctype = request
        for signature in ("first", "second"):
            self.fragments["caller", signature, 1] = _Fragment(
                self.body, (self.pair,), ("known", "outer", "nested", "last"), ())
            self.assertIs(self.recorder.lookup(self.fn, signature), self.body)
        self.assertEqual(list(spellings), ["known", "outer", "nested", "last"])
        self.assertEqual(calls, ["outer", "nested", "last"])

        # A dependency change invalidates the hit. Even a type declared
        # by a previous body must be replayable if that body disappears.
        self.recorder._digests["target"] = (3, False)
        self.assertIsNone(self.recorder.lookup(self.fn, "first"))
        request("last")
        request("known")
        self.recorder.capture(self.body)
        self.assertEqual(self.recorder.staged["caller", "first", 1].types, ("last", "known"))

    def test_table_facts_are_shared_only_within_one_request(self):
        symbol = module_c._SYMBOL, "target"
        external = module_c._EXTERNAL, "target"
        passed = module_c._PASSED, "target"
        expected = ((symbol, "old"), (external, False), (passed, (1,)))
        other = SimpleNamespace(value="other", token=self.fn.token)
        for fn in (self.fn, other):
            self.fragments[fn.value, "sig", 1] = _Fragment(self.body, expected, (), ())
        params = [SimpleNamespace(attrs={"binding": i}) for i in (4, 7)]
        self.recorder._functions = module_c._Functions({"target": SimpleNamespace(attrs={"params": params})})
        self.recorder._digests["other"] = (1, False)
        self.recorder.tables = {module_c._SYMBOL: {"target": "old"}, module_c._EXTERNAL: set(),
                                module_c._PASSED: {"target": {7}}}
        with patch.object(self.recorder, "_fact", wraps=self.recorder._fact) as fact:
            for fn in (self.fn, other):
                self.assertIs(self.recorder.lookup(fn, "sig"), self.body)
            self.assertEqual(fact.call_count, 3)

        held = module_c.KeptC()
        held.fragments = self.recorder.staged
        later = module_c._Recorder(SimpleNamespace(ir=None), held, None)
        later.environment, later.changed = (), False
        later._digests["caller"] = (1, False)
        later._functions = module_c._Functions(dict.copy(self.recorder._functions))
        later._spellings = _ObservedSpellings({})
        later.tables = {**self.recorder.tables, module_c._PASSED: {"target": {4}}}
        self.assertIsNone(later.lookup(self.fn, "sig"))
        self.assertEqual(later.reason, "a fact that it read changed: passed")

    def test_reporting_a_failed_dependency_does_not_repeat_the_prefix(self):
        self.fragments["caller", "sig", 1] = _Fragment(
            self.body, (self.pair, ("changed", 3), ("unreachable", 5)), (), ())
        self.recorder._digests["changed"] = (4, False)
        with patch.object(self.recorder, "_digest", wraps=self.recorder._digest) as digest:
            self.assertIsNone(self.recorder.lookup(self.fn, "sig"))
            self.assertEqual(self.recorder.reason, "a function that it read changed")
            self.assertEqual([call.args[0] for call in digest.call_args_list], ["caller", "target", "changed"])
        self.assertEqual(self.fragments.key_walks, 0)
        self.recorder.capture(self.body)
        self.assertIsNone(self.recorder.lookup(self.fn, "new"))
        self.assertEqual(self.recorder.reason, "its signature changed")
