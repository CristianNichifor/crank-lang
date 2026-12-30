"""The first check of a module reads the interfaces below it without changing what it takes or keeps."""
from pathlib import Path
import unittest

from crank_lang.frontend.frontend import Node
from crank_lang.incremental.module_store import ModuleStore
from crank_lang.incremental.module_unit import CheckedModule, ModuleUnit


KEYED = ("type_operands", "runtime_arity", "type_spellings")


def interface(path, **tables):
    module = CheckedModule(path, "", (), {})
    module.tables = {
        "modules": {}, "exported_constants": {}, "exported_aliases": {}, "core_only": set(),
        "type_operands": {}, "runtime_arity": {}, "type_spellings": {}, "trait_table": {},
        "enums": set(), "distinct_types": set(), "host_symbols": None, **tables}
    return module


class ImportedInterfaces(unittest.TestCase):
    def setUp(self):
        store = ModuleStore("main.crk")
        self.unit = ModuleUnit(store, store.entry, None)
        self.unit.trait_table = {}

    def declare(self, module, *names):
        module.forms = {name: Node("fn", None, name) for name in names}
        return module

    def test_module_without_a_reached_declaration_is_recorded_but_not_taken(self):
        class Untaken(CheckedModule):
            def take(self, name): raise AssertionError(f"took {name}")

        idle = self.declare(Untaken("idle", "", (), {}), "m1__a", "m1__b")
        empty = CheckedModule("empty", "", (), {})
        used = self.declare(CheckedModule("used", "", (), {}), "m3__last", "m3__other", "m3__first")
        used.imported = {"m3__first": 1, "m3__other": 2}
        self.unit.adopted = {"idle": idle, "empty": empty, "used": used}
        taken = self.unit._take_imports({"m3__first", "m3__last", "m9__absent"})
        self.assertEqual([node.value for node in taken], ["m3__last", "m3__first"])
        self.assertEqual(self.unit.import_facts, {"m3__first": 1})
        # Reuse asks for the entry of every module below, also of one that gave nothing.
        self.assertEqual(self.unit.used_forms, {"idle": set(), "empty": set(), "used": {"m3__last", "m3__first"}})

    def test_reach_follows_constants_across_modules_and_stops_at_adopted_ones(self):
        low = self.declare(CheckedModule("low", "", (), {}), "m1__N", "m1__unused")
        low.constant_names = {"@size": "m1__N"}
        high = self.declare(CheckedModule("high", "", (), {}), "m2__call")
        high.mentions = {"m2__call": {"@size", "m3__hidden"}}
        self.unit.adopted = {"low": low, "high": high}
        self.assertEqual(self.unit._reached(["m2__call"]), {"m1__N", "m2__call"})
        self.unit.adopted["hidden"] = self.declare(CheckedModule("hidden", "", (), {}), "m3__hidden")
        self.assertEqual(self.unit._reached(["m2__call"]), {"m1__N", "m2__call", "m3__hidden"})

    def kept(self, *below):
        """What a module with the name "own" keeps above these interfaces."""
        path = Path("worker.crk")
        unit = ModuleUnit(ModuleStore("main.crk"), path, None)
        unit.trait_table = {}
        for module in below: unit._adopt(module)
        for name in ("modules", "exported_constants", "exported_aliases"): getattr(unit, name)[path] = {}
        unit.core_only[path] = set()
        for name in KEYED: getattr(unit, name)["own"] = name
        unit.trait_table["own"] = {"call": Node("fn", None, "m1__call"), "private": Node("fn", None, "m1__private")}
        unit.enums.add("own")
        unit.distinct_types.add("own")
        unit.used_forms = {module.path: set() for module in below}
        checked = self.declare(CheckedModule(path, "", (), {}), "m1__call")
        checked.keep(unit)
        return checked

    def test_kept_tables_leave_out_every_key_of_the_modules_below(self):
        def lower(path, *keys):
            return interface(path, **{name: dict.fromkeys(keys, path) for name in KEYED},
                             trait_table={key: {} for key in keys}, enums=set(keys), distinct_types=set(keys))

        # Two modules share a key, and one has the name of a key of this module.
        cases = (((), {"own"}), ((lower("low", "a", "b"),), {"own"}),
                 ((lower("low", "a", "b"), lower("high", "b", "c")), {"own"}),
                 ((lower("low", "a"), lower("high", "own")), set()))
        for below, expected in cases:
            with self.subTest(below=[module.path for module in below]):
                checked = self.kept(*below)
                for name in (*KEYED, "trait_table", "enums", "distinct_types"):
                    self.assertEqual(set(checked.tables[name]), expected, name)
                if expected:
                    self.assertEqual({name: checked.tables[name]["own"] for name in KEYED}, {name: name for name in KEYED})
                    self.assertEqual(checked.tables["trait_table"]["own"], {"call": checked.forms["m1__call"]})
                self.assertEqual(checked.reach, tuple(module.path for module in below))


if __name__ == "__main__":
    unittest.main()
