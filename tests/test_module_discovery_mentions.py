"""Fresh module discovery and its interface can share one generic body scan."""
from pathlib import Path
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Node, Ty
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
