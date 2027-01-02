"""Incremental digest setup on mock joined functions, without C emission."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.incremental import module_c


class CountedTable(dict):
    walks = 0

    def values(self):
        self.walks += 1
        return super().values()


class DigestIndexTests(unittest.TestCase):
    def setUp(self):
        self.fn = SimpleNamespace(value="read")
        self.functions = CountedTable(read=self.fn)
        self.held = module_c.KeptC()
        self.entry = (self.fn, (20, False), (b"original", False))
        self.held.digests = CountedTable({id(self.fn): self.entry})

    def test_unchanged_function_needs_no_secondary_indexes(self):
        contents = module_c._Contents({}, self.held, self.functions)
        self.assertEqual(contents.digest(self.fn), self.entry[1])
        self.assertEqual((self.functions.walks, self.held.digests.walks), (0, 0))

    def test_emitter_copy_and_relowered_function_keep_distinct_identities(self):
        relowered = self.functions["read"] = SimpleNamespace(value="read")
        copy = SimpleNamespace(value="read")
        self.functions["new"] = SimpleNamespace(value="new")
        contents = module_c._Contents({}, self.held, self.functions)
        with patch.object(module_c, "_declaration_content", side_effect=lambda fn: fn.value), \
                patch.object(module_c, "_content", return_value=self.entry[2]):
            self.assertEqual(contents.digest(copy), self.entry[2])
            self.assertEqual(self.held.digests.walks, 0)
            self.assertEqual(contents.digest(relowered), self.entry[1])
            contents.digest(self.functions["new"])
        self.assertEqual((self.functions.walks, self.held.digests.walks), (0, 1))
        self.assertEqual(self.held.digests, {id(self.fn): self.entry})


class KeptContentTests(unittest.TestCase):
    @staticmethod
    def function(*files, at=1):
        from crank_lang.frontend.frontend import Node, Token
        token = Token("name", "f", 0, 1, at, 1, "a")
        children = [Node("name", Token("id", "n", 0, 1, at, 1, file), "n") for file in files]
        return Node("fn", token, "f", children)

    def test_only_same_file_tokens_skip_their_own_reduction(self):
        from crank_lang.backends.c import emission_fragments
        reduce = emission_fragments._token_content
        seen = []

        def observe():
            ordinary = reduce()

            def token(item):
                seen.append(item.file)
                return ordinary(item)
            return token

        fn = self.function("a", "a", "b", "a", "b")
        fn.attrs["token"] = fn.children[0].token
        with patch.object(emission_fragments, "_token_content", observe):
            self.assertIsNotNone(module_c._kept_content(fn))
        self.assertEqual(seen, ["a", "b", "b", "a"])

    def test_keys_agree_with_full_walk_on_file_changes_shared_nodes_and_attributes(self):
        from itertools import product
        variants = [self.function(*files) for files in product("ab", repeat=3)]
        shared = self.function("a", at=9)
        shared.children *= 3
        variants.append(shared)
        for key in ("kind", "value", "token", "extra", "text", "attrs", "children"):
            fn = self.function("a", "a", "a")
            node = fn.children[0]
            if key == "token": node.token = ("id", "n")
            elif key == "text":
                from dataclasses import replace
                node.token = replace(node.token, text="changed")
            elif key == "attrs": node.attrs["flag"] = True
            elif key == "children": node.children.append(fn.children[1])
            else: setattr(node, key, "changed")
            variants.append(fn)
        old, new = {}, {}
        for fn in variants:
            plain = module_c._content(module_c._declaration_content(fn))
            compact = module_c._kept_content(fn)
            self.assertIsNotNone(compact)
            self.assertEqual(old.setdefault(plain, compact), compact)
            self.assertEqual(new.setdefault(compact, plain), plain)
        self.assertEqual(len(old), len(variants) - 1)
        shared.children[0].children.append(shared)
        self.assertIsNone(module_c._kept_content(shared))

    def test_cold_is_lazy_and_only_the_first_edit_walks_the_prior_function(self):
        from crank_lang.support.compiler_profile import CompilerProfiler
        held = module_c.KeptC()
        keys = []
        for turn, fn in enumerate([self.function("a"), self.function("a", at=8), self.function("b")]):
            contents = module_c._Contents({}, held, {"f": fn})
            profiler = contents.setup_profile = CompilerProfiler()
            with patch.object(module_c, "_kept_content", wraps=module_c._kept_content) as walk:
                keys.append(contents.digest(fn))
                self.assertEqual(keys[-1], contents.digest(fn))
                self.assertEqual(walk.call_count, (0, 2, 1)[turn])
            self.assertEqual(profiler.counters.get("prior declarations", 0), int(turn == 1))
            self.assertEqual(profiler.counters.get("current declarations", 0), int(turn > 0))
            if turn == 1:
                self.assertIs(next(iter(held.digests.values()))[2], module_c._UNKNOWN)
            held.digests = {id(fn): contents.digests[id(fn)]}
        self.assertEqual(keys[0], keys[1])
        self.assertNotEqual(keys[1], keys[2])


class RecordDigestTests(unittest.TestCase):
    @staticmethod
    def record(name, **attrs):
        from crank_lang.frontend.frontend import Node, Token
        return Node("record", Token("name", name, 0, 0, 1, 1), name, attrs=attrs)

    def capture(self, records, prior=None, *, close=()):
        ir = SimpleNamespace(records=records, closure_environments={}, must_consume=(), must_close=close,
                             module_names={}, made_names={}, foreign_functions={}, native_providers={}, exports={})
        backend = SimpleNamespace(ir=ir, audit_ir=False, trap_reports=False, release_reports=False,
                                  debug_lines=False, no_trap=False, memory_limit=None, provider_enabled=False,
                                  task_file_pair_experiment=False)
        held = module_c.KeptC()
        if prior is not None: held.records = prior
        recorder = module_c._Recorder(backend, held, None)
        with patch.object(module_c, "_declaration_content", wraps=module_c._declaration_content) as walk:
            facts = recorder._program_facts()
        return facts, recorder.records, [call.args[0].value for call in walk.call_args_list]

    def test_only_replaced_records_are_walked_even_with_equal_content(self):
        a, b = self.record("A"), self.record("B")
        facts, held, walks = self.capture({"A": a, "B": b})
        self.assertIsNotNone(facts)
        self.assertEqual(walks, ["A", "B"])
        other = self.record("B")
        replay, newer, walks = self.capture({"A": a, "B": other}, held)
        self.assertEqual(walks, ["B"])
        self.assertEqual(facts, replay)
        self.assertIs(held["B"][0](), b)
        self.assertIs(newer["B"][0](), other)
        changed = self.record("B", shareable=True)
        edited, _, walks = self.capture({"A": a, "B": changed}, newer)
        self.assertEqual(walks, ["B"])
        self.assertNotEqual(facts, edited)
        self.assertEqual(edited, self.capture({"A": a, "B": changed})[0])

    def test_reuse_still_tracks_order_removals_and_program_facts(self):
        a, b = self.record("A"), self.record("B")
        facts, held, _ = self.capture({"A": a, "B": b})
        for records, close in [({"B": b, "A": a}, ()), ({"A": a}, ()), ({"A": a, "B": b}, ("A",))]:
            changed, current, walks = self.capture(records, held, close=close)
            self.assertEqual(walks, [])
            self.assertEqual(list(current), list(records))
            self.assertNotEqual(facts, changed)

    def test_expired_records_and_uncacheable_declarations(self):
        import gc
        _, held, _ = self.capture({"A": self.record("A")})
        gc.collect()
        self.assertIsNone(held["A"][0]())
        cycle = self.record("A")
        cycle.children.append(cycle)
        facts, current, walks = self.capture({"A": cycle}, held)
        self.assertEqual(walks, ["A"])
        self.assertIsNone(facts)
        self.assertEqual(current, {})
