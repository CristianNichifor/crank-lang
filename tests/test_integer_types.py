"""crank_lang/integer_types.py is the only list of integer types."""
import ast
import ctypes
import json
from pathlib import Path
import shutil
import struct
import subprocess
import unittest

from crank_lang.integer_types import INTEGER_RANGES, INTEGER_TYPES, LANGUAGE_INTEGERS

ROOT = Path(__file__).resolve().parent.parent
TABLE = ROOT / "crank_lang/integer_types.py"
# Files that may still name three or more types together, with the number of places and the reason.
ALLOWED_LISTS = {
    # The fuzzer draws from some types only, and their order is part of what a seed means.
    "tools/checks/fuzz_differential.py": 3,
}
# Files that may read a width from a type name: these places handle f32 and f64, which have no table.
ALLOWED_NAME_WIDTHS = {
    "crank_lang/frontend/frontend.py": 1,
    "crank_lang/backends/direct_wasm/direct_wasm_io.py": 3,
    # The name of a Wasm value type, not of a language type.
    "crank_lang/backends/direct_wasm/wasm_numeric.py": 1,
}


def name_lists(source):
    """Lines of the innermost expressions that name three or more integer types.

    Ty("u8") makes one type and is not counted; neither are strings in separate statements."""
    found = []

    def names(node):
        if isinstance(node, ast.Constant): return {node.value} & INTEGER_TYPES.keys() if type(node.value) is str else set()
        inside = set()
        for child in ast.iter_child_nodes(node): inside |= names(child)
        if isinstance(node, ast.stmt) or isinstance(node, ast.Call) and ast.unparse(node.func) == "Ty": return set()
        if len(inside) < 3 or not isinstance(node, ast.expr): return inside
        found.append(node.lineno)
        return set()

    names(ast.parse(source))
    return found


def name_widths(source):
    """Lines that take a width from a type name: int(name[1:])."""
    return [node.lineno for node in ast.walk(ast.parse(source))
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "int" and node.args
            and isinstance(node.args[0], ast.Subscript) and isinstance(node.args[0].slice, ast.Slice)
            and isinstance(node.args[0].slice.lower, ast.Constant) and node.args[0].slice.lower.value == 1
            and ast.unparse(node.args[0].value) != "raw_name"]  # an archive member, not a type


class IntegerTypeTableTests(unittest.TestCase):
    def check_sources(self, search, allowed, advice):
        files = [path for top in ("crank_lang", "tools/checks") for path in sorted((ROOT / top).rglob("*.py"))]
        self.assertGreater(len(files), 50)
        for path in files:
            name = path.relative_to(ROOT).as_posix()
            if path == TABLE: continue
            with self.subTest(name):
                lines = search(path.read_text())
                self.assertEqual(len(lines), allowed.get(name, 0), f"{name}, lines {lines}: {advice}")

    def test_no_other_list_names_the_integer_types(self):
        self.check_sources(name_lists, ALLOWED_LISTS,
                           "read crank_lang/integer_types.py, or derive a named subset from it")

    def test_no_width_is_read_from_a_type_name(self):
        self.check_sources(name_widths, ALLOWED_NAME_WIDTHS, "use INTEGER_TYPES[name].bits")

    def test_the_search_finds_every_way_to_write_a_list(self):
        for source in ('A = {"i32", "i64", "u8"}', 'A = frozenset((\n"i32",\n"i64",\n"u8"))',
                       'A = {"i32": 4, "u32": 4, "u64": 8}', 'A = {4: "i32", 8: "u64", 1: "u8"}',
                       'if x == "i32" or x == "i64" or x == "u8": pass',
                       'A = 64 if x in {"i64", "u64"} else 8 if x == "u8" else 32',
                       'def f(x):\n    return x in ["u8", "u16", "i8"]'):
            with self.subTest(source): self.assertEqual(len(name_lists(source)), 1)
        for source in ('A = {"i32", "i64"}', 'A = "i32"\nB = "i64"\nC = "u8"', 'f(Ty("i32"), Ty("i64"), Ty("u8"))', 'f("i32, i64, u8")'):
            with self.subTest(source): self.assertEqual(name_lists(source), [])
        self.assertEqual(name_widths("bits = int(ty.name[1:])\nbits = int(name[1:])"), [1, 2])

    def test_rows_agree_with_themselves(self):
        for name, row in INTEGER_TYPES.items():
            with self.subTest(name):
                self.assertEqual((name[0] == "i", name.endswith("size") or int(name[1:]) == row.bits), (row.signed, True))
                self.assertEqual(struct.calcsize(row.struct_code) * 8, row.bits)
                struct.pack(row.struct_code, row.low), struct.pack(row.struct_code, row.high)
                for value in (row.low - 1, row.high + 1):
                    with self.assertRaises(struct.error): struct.pack(row.struct_code, value)
                kind = getattr(ctypes, "c_" + row.public_c_name.removesuffix("_t"))
                self.assertEqual((ctypes.sizeof(kind) * 8, kind(-1).value < 0), (row.bits, row.signed))
                self.assertEqual(row.c_name, f"uni_{'i' if row.signed else 'u'}{row.bits}")
                self.assertEqual(row.wasm_value, "i64" if row.bits == 64 else "i32")
                narrow = "" if row.bits >= 32 else str(row.bits)
                self.assertEqual(row.wasm_store, f"{row.wasm_value}.store{narrow}")
                self.assertEqual(row.wasm_load, f"{row.wasm_value}.load{narrow}{narrow and ('_s' if row.signed else '_u')}")

    @unittest.skipUnless(shutil.which("node"), "needs node")
    def test_the_javascript_adapter_knows_the_same_types(self):
        calls = [(name, str(value)) for name, row in INTEGER_TYPES.items()
                 for value in (row.low, row.high, row.low - 1, row.high + 1)]
        script = ("import { scalarArgument } from " + json.dumps((ROOT / "runtime/js/wasm-values.mjs").as_uri()) + ";"
                  "console.log(JSON.stringify(" + json.dumps(calls) + ".map(([type, text]) => {"
                  "try { return String(scalarArgument(type, text)); } catch { return null; } })));")
        run = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        expected = [text if name in LANGUAGE_INTEGERS and INTEGER_RANGES[name][0] <= int(text) <= INTEGER_RANGES[name][1]
                    else None for name, text in calls]
        self.assertEqual(json.loads(run.stdout), expected)


if __name__ == "__main__":
    unittest.main()
