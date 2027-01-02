"""Fresh module discovery and its interface can share one generic body scan."""
from pathlib import Path
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Node, Ty
from crank_lang.ir import stable_names
from crank_lang.semantics import module_interface
from crank_lang.incremental import module_unit
from crank_lang.incremental.module_store import ModuleStore
from crank_lang.incremental.module_unit import CheckedModule, ModuleUnit, names_in


def function(name, read, generic=True):
    parameter = Node("param", None, "t", attrs={"type": Ty("Type"), "comptime": generic})
    return Node("fn", None, name, [Node("name", None, read)],
                {"params": [parameter], "export": False, "return": Ty("m3__Item")})


class DiscoveryMentions(unittest.TestCase):
    def setUp(self):
        store = ModuleStore("main.crk")
        self.path = Path("worker.crk")
        self.unit = unit = ModuleUnit(store, self.path, None)
        unit.modules[self.path] = {"map": "m1__map"}
        unit.trait_table = {}
        unit.exported_constants[self.path] = {}
        unit.exported_aliases[self.path] = {}

    def declare(self, nodes):
        checked = CheckedModule(self.path, "", (), {})
        checked.nodes = {node.value: node for node in nodes}
        checked._declare(self.unit)
        self.assertFalse(self.unit.full_mentions)
        for name, form in checked.forms.items():
            self.assertEqual(checked.mentions[name], names_in(form))
        return checked

    def test_import_scan_keeps_embedded_generated_names_and_nested_values(self):
        class EmptyAttrs(dict):
            def values(self):
                raise AssertionError("empty attribute scan")

        plain = Node("name", None, "local", attrs=EmptyAttrs())
        nested = Node("call", None, [Ty("slice", Ty("m1__Key")), {"m2__tag": "@constant_2_X"}],
                      [plain, Node("name", None, "pair(m2__a,m3__b)")],
                      {"type": Ty("Record", args=(Ty("@template_1_R"),))})
        self.assertEqual(names_in(nested), {"m1__Key", "m2__tag", "@constant_2_X", "pair(m2__a,m3__b)",
                                            "m2__a", "m3__b", "@template_1_R"})

    def test_generic_walk_feeds_discovery_and_private_interface_closure(self):
        generic = function("m1__map", "m1__inner")
        private = function("m1__inner", "m2__key")
        own = [generic, private]
        with patch.object(module_unit, "names_in", wraps=names_in) as scan:
            self.assertEqual(self.unit._own_names(own), names_in(own))
            checked = self.declare(own)
        walked = [arg.args[0].value for arg in scan.call_args_list if isinstance(arg.args[0], Node)]
        self.assertEqual(walked, ["m1__map", "m1__inner"])
        self.assertEqual(set(checked.forms), {"m1__map", "m1__inner"})
        generic.children[0].value = "changed"
        self.assertEqual(checked.forms["m1__map"].children[0].value, "m1__inner")
        self.assertIn("m2__key", checked.mentions["m1__inner"])

    def test_leaf_skips_import_walk_but_preserves_private_generic_dependencies(self):
        generic = function("m1__map", "m1__inner")
        private = function("m1__inner", "m1__self")
        with patch.object(module_unit, "names_in", side_effect=AssertionError("no imports to select")):
            self.assertEqual(self.unit._reached([generic, private]), set())
        checked = self.declare([generic, private])
        self.assertEqual(set(checked.forms), {"m1__map", "m1__inner"})
        self.assertIn("m1__inner", checked.mentions["m1__map"])

    def test_each_source_spelling_set_is_read_only_once_per_discovery(self):
        class Held(dict):
            def __getitem__(self, path):
                counts.append(path)
                return super().__getitem__(path)

        counts = []
        self.unit.store.held = Held({self.path: (None, None, None, frozenset({"own"})),
                                     "base": (None, None, None, frozenset({"below"}))})
        self.unit.adopted["base"] = CheckedModule("base", "", (), {})
        self.unit.program = Node("program", None)
        self.unit.store.imports = []
        with patch.object(self.unit, "visit"), patch.object(self.unit, "adapt_entry") as adapt:
            self.unit.discover(self.path)
        adapt.assert_not_called()
        for word in ("own", "below", "absent"):
            self.assertEqual(self.unit._spells((word,)), word != "absent")
        self.assertEqual(counts, [self.path, "base"])

    def test_header_only_and_removed_metadata_stay_out_of_mentions(self):
        for generic in (False, True):
            with self.subTest(generic=generic):
                fn = function("m1__map", "m2__body", generic)
                fn.attrs["declaration_id"] = "m2__metadata"
                self.assertIn("m2__body", self.unit._own_names([fn]))
                checked = self.declare([fn])
                self.assertNotIn("m2__metadata", checked.mentions[fn.value])
                self.assertEqual("m2__body" in checked.mentions[fn.value], generic)

    def test_new_node_with_same_name_and_subsequent_discovery_do_not_reuse(self):
        old = function("m1__map", "m2__old")
        replacement = function("m1__map", "m2__new")
        self.unit._own_names([old])
        self.assertIn("m2__new", self.declare([replacement]).mentions[old.value])
        self.unit._own_names([old])
        old.children[0].value = "m2__updated"
        self.unit._own_names([old])
        self.assertIn("m2__updated", self.declare([old]).mentions[old.value])


class StableInterfaceNames(unittest.TestCase):
    def test_repeat_word_and_plain_fields_skip_retokenization(self):
        names = stable_names.StableNames(("", "dep"))
        with patch.object(stable_names, "_WORD", wraps=stable_names._WORD) as words:
            self.assertEqual(names.text("fn (m1__Item) -> i32"), "fn (dep::Item) -> i32")
            for name in ("local", "[]u8", "size_22", "π"):
                self.assertEqual(names.text(name), name)
            self.assertEqual(names.text("m1__Item"), "dep::Item")
            self.assertEqual(words.sub.call_count, 1)
        self.assertEqual(stable_names.StableNames(("", "other")).text("m1__Item"), "other::Item")

    def test_repeated_and_generated_words_match_the_full_rewrite(self):
        class FullScan(stable_names.StableNames):
            def text(self, text):
                return stable_names._WORD.sub(lambda match: self._word(match[0]), text)

        values = ("", "value", "value(π)", "size_3", "m0__main", "m1__Id", "@template_1_Item",
                  "@constant_1_S", "__destroy_m1__Key", "m99__user", "@data_1", "@data_2",
                  "fn (m1__Id, []@data_1) -> value", "prefix_m1__Item", "__destroy_")
        for made in ({}, {"value": "m1__Result", "@data_1": "m1__Box(value)", "π": "m1__pi"}):
            names = stable_names.StableNames(("", "dep"), made)
            reference = FullScan(("", "dep"), made)
            for value in (*values, *reversed(values)):
                self.assertEqual(names.text(value), reference.text(value), value)

    def test_placed_values_keep_canonical_order_with_made_names(self):
        data = module_interface.PlainData()
        data.names = stable_names.StableNames(("", "dep"), {"local": "m1__Key"})
        data.placed = {}
        values = ["local", "length_1", "@tmp_221_35", "loop__cursor_38", "@tmp_221_35", "m1__Key"]
        with patch.object(module_interface, "_PLACED", wraps=module_interface._PLACED) as placed:
            self.assertEqual(data.data(values), ["dep::Key", "length_1", "@tmp_0", "loop__cursor_1",
                                                "@tmp_0", "dep::Key"])
            self.assertEqual(placed.fullmatch.call_count, 4)
