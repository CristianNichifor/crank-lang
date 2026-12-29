"""C symbol and result conventions for synthetic function declarations."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from crank_lang.backends.c.backend import CBackend, Ty, VOID


class Functions(dict):
    walks = 0

    def items(self):
        self.walks += 1
        return super().items()


def declaration(result, **attrs):
    return SimpleNamespace(attrs={"return": result, **attrs})


class FunctionTables(unittest.TestCase):
    def test_one_walk_keeps_result_packing_private_to_direct_calls(self):
        void = Ty("error", elem=VOID)
        word = Ty("error", elem=Ty("u32"))
        functions = Functions([
            ("test", declaration(void)),
            ("foreign", declaration(word, c_symbol="foreign")),
            ("callback", declaration(void, indirect_target=True)),
            ("plain", declaration(Ty("u32"))),
            ("wide", declaration(Ty("error", elem=Ty("u64")))),
            ("nothing", declaration(void)),
            ("small", declaration(word, specialization_identity="small(u32)")),
            ("flag", declaration(Ty("error", elem=Ty("bool")))),
        ])
        backend = object.__new__(CBackend)
        backend.ir = SimpleNamespace(functions=functions)
        backend.external_functions = {"test"}
        backend.names = Mock()
        backend.names.symbol.side_effect = lambda prefix, name, identity: prefix + (identity or name)
        backend._function_tables()
        self.assertEqual(functions.walks, 1)
        self.assertEqual(list(backend.function_symbols), list(functions))
        self.assertEqual(backend.function_symbols["test"], "uni_test")
        self.assertEqual(backend.function_symbols["foreign"], "u_function_foreign")
        self.assertEqual(backend.function_symbols["small"], "u_function_small(u32)")
        self.assertEqual(backend.typed_void_results, {"nothing"})
        self.assertEqual(backend.typed_word_results, {"small", "flag"})

    def test_collisions_still_fail(self):
        backend = object.__new__(CBackend)
        backend.ir = SimpleNamespace(functions={"a": declaration(VOID), "b": declaration(VOID)})
        backend.external_functions = set()
        backend.names = Mock()
        backend.names.symbol.return_value = "duplicate"
        with self.assertRaisesRegex(ValueError, "Two functions map to one C symbol"):
            backend._function_tables()
