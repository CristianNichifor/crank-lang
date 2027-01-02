"""A cold module check walks the declarations of a module below only where one of them is reached."""
from pathlib import Path
import tempfile
import unittest

from crank_lang.frontend.frontend import Node
from crank_lang.incremental import program_join
from crank_lang.incremental.module_store import ModuleStore
from crank_lang.incremental.module_unit import CheckedModule, ModuleUnit, WholeProgram
from crank_lang.tooling.lsp_index import OpeningStore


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

    def test_shared_provider_is_indexed_once_per_opening_and_edits_match_fresh(self):
        class CountedOpening(OpeningStore):
            def _check(self, path):
                super()._check(path)
                if path == shared:
                    module = self.modules[path]
                    module.forms = Forms(module.forms)

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        (root / "crank.toml").write_text("", encoding="utf-8")
        source = 'pub fn value() -> i32 { return 7 }\n'
        shared, main = root / "shared.crk", root / "main.crk"
        names = ("left", "right", "middle")
        importer = 'import "project:shared"\npub fn read() -> i32 { return shared.value() }\n'
        entry = ''.join(f'import "project:{name}"\n' for name in names)
        entry += 'fn main() { print(left.read(), right.read(), middle.read()) }\n'
        # No source has been saved. A second disk probe during the module
        # check used to reject even the entry loaded from this overlay.
        buffers = {str(main): entry, str(shared): source}
        for name in names: buffers[str(root / f"{name}.crk")] = importer
        store = CountedOpening(main, buffers)

        def compare():
            self.assertEqual(store.check_resident().diagnostics, [])
            self.assertIsNone(store._declaration_owners)
            fresh = OpeningStore(main, buffers)
            self.assertEqual(fresh.check_resident().diagnostics, [])
            for path, module in fresh.modules.items():
                self.assertEqual(store.modules[path].items, module.items)

        compare()
        # Three direct importers and the entry need the index. Only the
        # three direct importers also walk the forms to take a declaration.
        self.assertEqual(store.modules[shared].forms.walks, 4)
        left = str(root / "left.crk")
        for value in ("answer", "value"):
            buffers[str(shared)] = source.replace("value", value)
            for name in names:
                buffers[str(root / f"{name}.crk")] = importer.replace("value", value)
            compare()
            buffers[left] = "// moved\n" + buffers[left]
            compare()
        buffers[left] = importer
        compare()
        del buffers[str(shared)]
        with self.assertRaisesRegex(WholeProgram, "missing module"):
            store.check_resident()
        self.assertIsNone(store._declaration_owners)
        buffers[str(shared)] = source
        compare()

    def test_same_path_replacement_and_colliding_constant_keep_scan_semantics(self):
        original = below("dep", "m1__a")
        replacement = below("dep", "m1__b", constants={"m1__b": "m1__b"})
        unit = self.unit(original)
        unit.store._declaration_owners = {}
        self.assertEqual(unit._reached(["m1__a"]), {"m1__a"})
        unit.adopted["dep"] = replacement
        reached, scanned, selected = self.both(unit, ["m1__a", "m1__b"])
        self.assertEqual(reached, {"m1__b"})
        self.assertIsNone(unit.providers)
        self.assertEqual(selected, scanned)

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

    def test_warm_reach_skips_form_walk_but_reads_fresh_copies_and_facts(self):
        dep = below("dep", "m1__a", "m1__b", mentions={"m1__a": {"m1__b"}}, imported={"m1__b": 1})
        unit = self.unit(dep)
        program_join.keep(unit.store)
        reached = unit._reached(["m1__a"])
        first = unit._take_imports(reached, unit.providers)
        self.assertEqual(dep.forms.walks, 2)
        first[0].attrs["mutated"] = True
        unit.previous_selection = unit.selection
        dep.imported["m1__b"] = 2
        again = unit._reached(["m1__a"])
        self.assertIs(unit.selection, unit.previous_selection)
        self.assertEqual(dep.forms.walks, 2)
        second = unit._take_imports(again, unit.providers)
        self.assertEqual(unit.import_facts, {"m1__b": 2})
        self.assertEqual(dep.forms.walks, 3)
        self.assertNotIn("mutated", second[0].attrs)
        self.assertIsNot(first[1], second[1])

    def test_warm_reach_rechecks_implicit_trait_and_task_inputs(self):
        dep = below("dep", "m1__host", "m1__apply", "m1__method")
        dep.hosts = ["m1__host"]
        dep.implementations = {"m1__method": ("m1__trait", ["m1__apply"])}
        unit = self.unit(dep)
        program_join.keep(unit.store)
        unit.named.add("dep")
        self.assertEqual(unit._reached(["m1__apply"]), {"m1__apply"})
        unit.previous_selection = unit.selection
        unit.trait_table["m1__trait"] = {"f": Node("fn", None, attrs={"trait_module": "base"})}
        self.assertEqual(unit._reached(["m1__apply"]), {"m1__apply", "m1__method"})
        unit.previous_selection = unit.selection
        unit.named.clear()
        self.assertEqual(unit._reached(["m1__apply"]), {"m1__apply"})
        unit.previous_selection = unit.selection
        unit.store.tasks.add(unit.path)
        self.assertEqual(unit._reached(["m1__apply"]), {"m1__apply", "m1__host"})

    def test_root_changes_and_dependency_order_are_checked_before_reuse(self):
        first = below("first", "m1__a", "m1__b", mentions={"m1__a": {"m1__b"}})
        second = below("second", "m1__a", "m2__c", mentions={"m1__a": {"m2__c"}})
        unit = self.unit(first, second)
        program_join.keep(unit.store)
        self.assertEqual(unit._reached(["m1__a"]), {"m1__a", "m2__c"})
        unit.previous_selection = unit.selection
        unit.adopted = {"second": second, "first": first}
        self.assertEqual(unit._reached(["m1__a"]), {"m1__a", "m1__b"})
        unit.previous_selection = unit.selection
        self.assertEqual(unit._reached(["m2__c"]), {"m2__c"})


if __name__ == "__main__":
    unittest.main()
