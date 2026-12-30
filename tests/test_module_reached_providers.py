"""A cold module check walks the declarations of a module below only where one of them is reached."""
import unittest

from crank_lang.frontend.frontend import Node
from crank_lang.incremental.module_store import ModuleStore
from crank_lang.incremental.module_unit import CheckedModule, ModuleUnit


class Forms(dict):
    """The declarations of a module, counting every walk over all of them."""
    walks = 0

    def __iter__(self):
        self.walks += 1
        return super().__iter__()


def below(path, *names, constants=None, mentions=None, imported=None):
    module = CheckedModule(path, "", (), {})
    module.forms = Forms((name, Node("fn", None, name)) for name in names)
    module.constant_names, module.mentions, module.imported = constants or {}, mentions or {}, imported or {}
    return module


def taken(unit, units):
    return [node.value for node in units], unit.used_forms, unit.import_facts


class ProvidersOfReachedDeclarations(unittest.TestCase):
    def unit(self, *modules):
        store = ModuleStore("main.crk")
        unit = ModuleUnit(store, store.entry, None)
        unit.trait_table = {}
        unit.adopted = {module.path: module for module in modules}
        return unit

    def both(self, unit, own):
        """What the scan of every module takes, and what the providers take."""
        reached = unit._reached(own)
        scanned = taken(unit, unit._take_imports(reached))
        return reached, scanned, taken(unit, unit._take_imports(reached, unit.providers))

    def test_a_module_that_gives_nothing_is_walked_once_and_not_again(self):
        idle = below("idle", "m1__a", "m1__b")
        other = below("other", "m4__x")
        used = below("used", "m3__last", "m3__other", "m3__first", imported={"m3__first": 1, "m3__other": 2})
        unit = self.unit(idle, other, used)
        reached = unit._reached(["m3__first", "m3__last", "m9__absent"])
        self.assertEqual(unit.providers, {"used"})
        # _reached reads every name once, to know its owner.
        self.assertEqual([module.forms.walks for module in (idle, other, used)], [1, 1, 1])
        units = unit._take_imports(reached, unit.providers)
        self.assertEqual([module.forms.walks for module in (idle, other, used)], [1, 1, 2])
        self.assertEqual(taken(unit, units), (
            ["m3__last", "m3__first"], {"idle": set(), "other": set(), "used": {"m3__last", "m3__first"}}, {"m3__first": 1}))
        # Without the providers every module is scanned, and the one that gives is scanned twice.
        unit._take_imports(reached)
        self.assertEqual([module.forms.walks for module in (idle, other, used)], [2, 2, 4])

    def test_providers_take_what_a_scan_of_every_module_takes(self):
        def modules():
            low = below("low", "m1__N", "m1__unused", constants={"@size": "m1__N"})
            high = below("high", "m2__call", "m2__far", mentions={"m2__call": {"@size", "m3__hidden"}, "m2__far": {"m4__x"}})
            return low, high, below("hidden", "m3__hidden", "m3__spare"), below("idle", "m4__x"), below("empty")

        for own, expected, providers in (
                (["m2__call"], {"m1__N", "m2__call", "m3__hidden"}, {"low", "high", "hidden"}),
                (["m2__far"], {"m2__far", "m4__x"}, {"high", "idle"}),
                (["@size"], {"m1__N"}, {"low"}),
                (["m9__absent"], set(), set())):
            with self.subTest(own=own):
                unit = self.unit(*modules())
                reached, scanned, selected = self.both(unit, own)
                self.assertEqual(reached, expected)
                self.assertEqual(unit.providers, providers)
                self.assertEqual(selected, scanned)
                self.assertEqual(set(selected[1]), {"low", "high", "hidden", "idle", "empty"})

    def test_a_name_with_two_owners_falls_back_to_the_scan(self):
        first, second = below("first", "m1__shared", "m1__a"), below("second", "m1__shared")
        unit = self.unit(first, second)
        reached, scanned, selected = self.both(unit, ["m1__shared"])
        self.assertIsNone(unit.providers)
        self.assertEqual(selected, scanned)
        self.assertEqual(selected[0], ["m1__shared", "m1__shared"])
        self.assertEqual(selected[1], {"first": {"m1__shared"}, "second": {"m1__shared"}})

    def test_a_constant_that_names_a_declaration_of_another_module_keeps_that_module(self):
        # The key belongs to one module, and the declaration it names stands in another.
        holder = below("holder", "m1__N")
        keyed = below("keyed", "m2__other", constants={"@size": "m1__N"})
        unit = self.unit(holder, keyed)
        reached, scanned, selected = self.both(unit, ["@size"])
        self.assertEqual(reached, {"m1__N"})
        self.assertEqual(unit.providers, {"holder"})
        self.assertEqual(selected, scanned)
        self.assertEqual(selected[0], ["m1__N"])


if __name__ == "__main__":
    unittest.main()
