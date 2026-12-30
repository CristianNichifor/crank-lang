"""A form taken by an importer is the copy that the plain walk made: equal, its own to write into, with the same shared leaves."""
from copy import deepcopy
import unittest

from crank_lang.frontend.frontend import Node, Token, Ty
from crank_lang.incremental.module_store import ModuleStore
from crank_lang.incremental.module_unit import CheckedModule, ModuleUnit, _SHARED, copy_form


def plain_copy(value):
    """copy_form as it was before attributes and tuples of shared values were taken whole."""
    kind = value.__class__
    if kind is Node:
        item = value.value if value.value.__class__ in _SHARED else plain_copy(value.value)
        children = [plain_copy(child) for child in value.children]
        attrs = {key: held if held.__class__ in _SHARED else plain_copy(held) for key, held in value.attrs.items()}
        return Node(value.kind, value.token, item, children, attrs)
    if kind in _SHARED: return value
    if kind is list or kind is tuple:
        items = [held if held.__class__ in _SHARED else plain_copy(held) for held in value]
        return items if kind is list else tuple(items)
    if kind is dict: return {key: held if held.__class__ in _SHARED else plain_copy(held) for key, held in value.items()}
    return deepcopy(value)


def token(text, line=1): return Token("name", text, 0, len(text), line, 1, "lib.crk")


def form():
    """A generic function with every kind of attribute a declaration carries."""
    i32, item = Ty("i32"), Ty("T")
    param = Node("param", token("xs"), "xs", [], {"type": Ty("slice", item), "comptime": False, "default": None})
    call = Node("call", token("len", 2), "m1__len", [Node("name", token("xs", 2), "xs"), Node("number", token("1", 2), 1)],
                {"type": i32, "args": (Node("name", token("xs", 2), "xs"), i32)})
    body = Node("block", token("{", 2), None, [Node("return", token("return", 2), None, [call])])
    return Node("fn", token("count"), "m1__count", [body], {
        "module_id": 1, "ret": i32, "params": [param], "type_params": ["T"], "names": ("m1__len", "@size"),
        "types": (i32, item), "trait_impl": ("m1__Countable", "count"), "bounds": {"T": [Ty("m1__Countable")], "seen": {"T"}},
        "constraints": [], "exported": True, "doc": None, "empty": ()})


def nodes(value, found=None):
    """Every node, list, dictionary and set of a tree, in the order of the walk."""
    found = [] if found is None else found
    if value.__class__ is Node:
        found += [value, value.children, value.attrs]
        nodes(value.value, found)
        for part in (*value.children, *value.attrs.values()): nodes(part, found)
    elif value.__class__ in (list, tuple):
        if value.__class__ is list: found.append(value)
        for part in value: nodes(part, found)
    elif value.__class__ is dict:
        found.append(value)
        for part in value.values(): nodes(part, found)
    elif value.__class__ is set: found.append(value)
    return found


def shared(value, found=None):
    """The tokens and types of a tree, which a copy keeps as they are."""
    found = [] if found is None else found
    if value.__class__ is Node:
        found.append(value.token)
        for part in (value.value, *value.children, *value.attrs.values()): shared(part, found)
    elif value.__class__ in (list, tuple):
        for part in value: shared(part, found)
    elif value.__class__ is dict:
        for part in value.values(): shared(part, found)
    elif value.__class__ in (Token, Ty): found.append(value)
    return found


class TakenForms(unittest.TestCase):
    def test_copy_equals_the_plain_walk_and_keeps_the_order_of_attributes(self):
        kept = form()
        made, expected = copy_form(kept), plain_copy(kept)
        self.assertEqual(made, expected)
        self.assertEqual(made, kept)
        for ours, theirs in zip(nodes(made), nodes(expected)):
            if ours.__class__ is Node: self.assertEqual(list(ours.attrs), list(theirs.attrs))
        self.assertEqual(list(made.attrs), list(kept.attrs))
        self.assertEqual(len(nodes(made)), len(nodes(expected)))

    def test_copy_has_its_own_nodes_and_containers(self):
        kept = form()
        made = copy_form(kept)
        ours, theirs = nodes(made), nodes(kept)
        self.assertEqual(len(ours), len(theirs))
        for copied, original in zip(ours, theirs): self.assertIsNot(copied, original)
        self.assertEqual(len({id(part) for part in ours}), len(ours))

    def test_copy_keeps_tokens_and_types_for_provenance(self):
        kept = form()
        ours, theirs = shared(copy_form(kept)), shared(kept)
        self.assertEqual(len(ours), len(theirs))
        for copied, original in zip(ours, theirs): self.assertIs(copied, original)

    def test_tuples_are_shared_only_when_nothing_in_them_can_be_written(self):
        kept = form()
        made = copy_form(kept)
        for name in ("names", "types", "trait_impl", "empty"): self.assertEqual(made.attrs[name], kept.attrs[name])
        call, original = made.children[0].children[0].children[0], kept.children[0].children[0].children[0]
        self.assertIsNot(call.attrs["args"], original.attrs["args"])
        self.assertIsNot(call.attrs["args"][0], original.attrs["args"][0])
        self.assertIs(call.attrs["args"][1], original.attrs["args"][1])
        self.assertIsNot(copy_form((1, [2])), None)
        mixed = (1, [2], "a")
        self.assertIsNot(copy_form(mixed)[1], mixed[1])
        self.assertEqual(copy_form(mixed), mixed)

    def test_writing_into_a_copy_leaves_the_kept_form_and_other_copies(self):
        kept = form()
        pristine = plain_copy(kept)
        first, second = copy_form(kept), copy_form(kept)
        first.attrs["checked"] = True
        first.attrs["params"][0].attrs["type"] = Ty("slice", Ty("i32"))
        first.attrs["params"].append(Node("param", token("n"), "n"))
        first.attrs["bounds"]["T"].clear()
        first.attrs["bounds"]["seen"].add("U")
        first.attrs["constraints"].append("T")
        first.children[0].children[0].children[0].children[0].attrs["type"] = Ty("i32")
        first.children[0].children.clear()
        self.assertEqual(kept, pristine)
        self.assertEqual(second, pristine)

    def test_leaves_and_empty_nodes(self):
        bare = Node("name", token("x"), "x")
        made = copy_form(bare)
        self.assertEqual(made, bare)
        self.assertIsNot(made.children, bare.children)
        self.assertIsNot(made.attrs, bare.attrs)
        for value in (None, True, 3, "m1__a", Ty("i32"), bare.token): self.assertIs(copy_form(value), value)
        self.assertEqual(copy_form([]), [])
        self.assertEqual(copy_form({}), {})

    def test_each_importer_takes_its_own_copy_with_the_same_facts(self):
        module = CheckedModule("lib", "", (), {})
        module.forms = {"m1__count": form(), "m1__other": Node("fn", token("other"), "m1__other")}
        module.imported = {"m1__count": object()}
        pristine = plain_copy(module.forms["m1__count"])
        taken = []
        for _ in range(2):
            store = ModuleStore("main.crk")
            unit = ModuleUnit(store, store.entry, None)
            unit.adopted = {"lib": module}
            units = unit._take_imports({"m1__count"})
            self.assertEqual([node.value for node in units], ["m1__count"])
            self.assertEqual(unit.used_forms, {"lib": {"m1__count"}})
            self.assertIs(unit.import_facts["m1__count"], module.imported["m1__count"])
            taken.append(units[0])
        self.assertIsNot(taken[0], taken[1])
        self.assertIsNot(taken[0], module.forms["m1__count"])
        taken[0].attrs["params"][0].attrs["checked"] = True
        self.assertEqual(taken[1], pristine)
        self.assertEqual(module.forms["m1__count"], pristine)
        self.assertIs(taken[1].token, module.forms["m1__count"].token)


if __name__ == "__main__":
    unittest.main()
