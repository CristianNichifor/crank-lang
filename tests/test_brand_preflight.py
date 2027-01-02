"""The slab pass needs only reachability until a binding actually carries a brand."""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Ty, VOID, id_type, slab_type
from crank_lang.semantics.origins import Brands, analyze_brands


def record(*fields):
    return SimpleNamespace(children=[SimpleNamespace(attrs={"type": ty}) for ty in fields])


def program(records, *bindings):
    return SimpleNamespace(records=records, functions={}, imported={},
                           binding_info={i: {"type": ty} for i, ty in enumerate(bindings)})


class BrandPreflightTests(unittest.TestCase):
    def assert_reachability(self, ir):
        old = Brands(ir)
        needed = any(old.has_id(ty) or old.has_slab(ty) or old.stray_ids(ty)
                     for ty in {info["type"] for info in ir.binding_info.values()})
        with patch.object(Brands, "run", autospec=True) as run:
            analysis = analyze_brands(ir)
            self.assertEqual(run.call_count, int(needed))
            if needed: run.assert_called_once_with(analysis)

    def test_buffers_close_field_paths_but_bindings_still_check_stray_ids(self):
        item = Ty("Item")
        for payload in (VOID, None, item, id_type(item), slab_type(item), Ty("Links")):
            for wrapper in ("buffer", "slice", "ref", "error"):
                ty = Ty(wrapper, payload)
                records = {"Item": record(Ty("Tag")), "Tag": record(VOID, item, ty),
                           "Links": record(id_type(item))}
                with self.subTest(payload=payload, wrapper=wrapper):
                    self.assert_reachability(program(records, item))
                    self.assert_reachability(program(records, ty))
                    self.assert_reachability(program(records, Ty("slice", Ty("buffer", ty))))
                    self.assert_reachability(program(records, Ty("Unrelated")))

    def test_recursive_declarations_with_a_late_brand(self):
        records = {str(i): record(Ty(str(i + 1))) for i in range(1500)}
        for leaf in (VOID, id_type(Ty("Node")), slab_type(Ty("Node"))):
            records["1500"] = record(Ty("0"), leaf)
            self.assert_reachability(program(records, Ty("0")))

    def test_repeated_enum_fields_are_read_once_per_declaration(self):
        class Counted(dict):
            reads = 0

            def get(self, name):
                self.reads += 1
                return super().get(name)

        # The formatter imports large unit enums through several records.
        words = record(*([VOID] * 100))
        for field in words.children: field.attrs = Counted(field.attrs)
        word = Ty("Word")
        records = {"Word": words, "Token": record(word, Ty("slice", word)),
                   "Parser": record(Ty("Token"), word)}
        ir = program(records, word, Ty("Token"), Ty("Parser"), Ty("ref", Ty("Parser")))
        with patch.object(Brands, "run", autospec=True) as run:
            analyze_brands(ir)
            run.assert_not_called()
        self.assertEqual([field.attrs.reads for field in words.children], [1] * 100)
