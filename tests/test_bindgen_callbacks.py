"""Callback spelling on the ABIs verified by bindgen's target probe."""
import unittest

from crank_lang.tooling.bindgen import Header, Unmapped


class CallbackBindings(unittest.TestCase):
    def test_wide_callback_arguments_and_results_use_target_fixed_width_types(self):
        for target in ({"windows": True}, {"macos": True}):
            with self.subTest(target=target):
                header = Header({}, "api.h", **target)
                self.assertEqual(header.type("long long (*)(unsigned long long)", "parameter"),
                                 "CFn(fn(u64) -> i64)")
                self.assertEqual(header.type("unsigned long long (*)(long long)", "field"),
                                 "CFn(fn(i64) -> u64)")
                self.assertEqual(header.type("long long", "parameter"), "c.LongLong")
                self.assertEqual(header.result("unsigned long long"), "c.UnsignedLongLong")

    def test_linux_reports_incompatible_callback_results_and_pointees(self):
        header = Header({}, "api.h")
        for spelling in ("unsigned long long (*)(void)", "void (*)(long long *)"):
            with self.subTest(spelling=spelling), self.assertRaisesRegex(Unmapped, "long long.*callback"):
                header.type(spelling, "parameter")
        self.assertEqual(header.type("long (*)(unsigned long)", "parameter"), "CFn(fn(u64) -> i64)")

    def test_linux_skips_only_the_hook_with_an_incompatible_row_id(self):
        # A SQLite-style update callback and the blob release callback can
        # share a header. An unrepresentable hook must leave release usable.
        def registration(name, callback):
            return {"kind": "FunctionDecl", "name": name, "type": {"qualType": f"void ({callback})"},
                    "inner": [{"kind": "ParmVarDecl", "name": "cb", "type": {"qualType": callback}}]}

        tree = {"inner": [
            {"kind": "TypedefDecl", "loc": {"file": "api.h", "line": 1}, "name": "sqlite3_int64",
             "type": {"qualType": "long long"}},
            registration("on_update", "void (*)(void *, int, const char *, const char *, sqlite3_int64)"),
            registration("on_release", "void (*)(void *)"),
        ]}
        header = Header(tree, "api.h")
        lines = header.generate("^on_")
        self.assertEqual(len(header.skipped), 1)
        self.assertRegex(header.skipped[0], "^on_update: .*long long.*callback")
        self.assertEqual(lines, ["// skipped " + header.skipped[0],
                                 'extern "C" fn on_release(cb: CFn(fn(NullableMutPtr(c.Opaque)) -> void));'])
