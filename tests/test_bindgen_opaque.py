"""An SDK's opaque handle remains pointer-only until a definition is available."""
import unittest

from crank_lang.tooling.bindgen import Header


def function(name, result, *args):
    return {"kind": "FunctionDecl", "name": name, "loc": {"file": "api.h", "line": 2},
            "type": {"qualType": f"{result} ({', '.join(args) or 'void'})"},
            "inner": [{"kind": "ParmVarDecl", "type": {"qualType": arg}} for arg in args]}


def header(*declarations, included=False, complete=False):
    record = {"kind": "RecordDecl", "name": "Handle", "tagUsed": "struct",
              "loc": {"file": "types.h" if included else "api.h", "line": 1}}
    if complete:
        record.update(completeDefinition=True,
                      inner=[{"kind": "FieldDecl", "name": "code", "type": {"qualType": "int"}}])
    return Header({"inner": [record, *declarations]}, "api.h")


class IncompleteHandles(unittest.TestCase):
    def test_return_type_is_refused_regardless_of_filter(self):
        for pattern in (".", "^copy_handle$"):
            with self.subTest(pattern=pattern):
                sdk = header(function("copy_handle", "struct Handle"))
                lines = sdk.generate(pattern)
                self.assertEqual(sdk.skipped, ["copy_handle: struct Handle is incomplete and passed by value"])
                self.assertNotIn('extern "C" fn copy_handle() -> Handle;', lines)
                self.assertEqual('extern "C" type Handle;' in lines, pattern == ".")

    def test_parameter_and_callback_refusals_preserve_pointer_apis(self):
        sdk = header(function("open_handle", "struct Handle *"),
                     function("take_handle", "void", "struct Handle"),
                     function("on_handle", "void", "void (*)(struct Handle)"),
                     function("close_handle", "void", "struct Handle *"), included=True)
        lines = sdk.generate(".")
        self.assertEqual(sdk.skipped, [f"{name}: struct Handle is incomplete and passed by value"
                                       for name in ("take_handle", "on_handle")])
        self.assertEqual(lines.count('extern "C" type Handle;'), 1)
        self.assertIn('extern "C" fn open_handle() -> NullableMutPtr(Handle);', lines)
        self.assertIn('extern "C" fn close_handle(a0: NullableMutPtr(Handle));', lines)

    def test_pointer_in_same_prototype_cannot_hide_missing_layout(self):
        sdk = header(function("combine", "void", "struct Handle *", "struct Handle"), included=True)
        self.assertEqual(sdk.generate("."), ["// skipped combine: struct Handle is incomplete and passed by value"])

    def test_complete_included_type_replaces_opaque_declaration(self):
        sdk = header(function("open_handle", "struct Handle *"),
                     function("copy_handle", "struct Handle"), included=True, complete=True)
        lines = sdk.generate(".")
        self.assertEqual(sdk.skipped, [])
        self.assertNotIn('extern "C" type Handle;', lines)
        self.assertIn('extern "C" type Handle {\n    code: i32,\n}', lines)
        self.assertIn('extern "C" fn copy_handle() -> Handle;', lines)
