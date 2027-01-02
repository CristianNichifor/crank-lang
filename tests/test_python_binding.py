"""module_ctypes.py: the exports of a native library called from Python through ctypes."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests.test_c_export_errors import SOURCE
from tests.test_c_exports import BORDER, CLANG, CExportTestCase

BORDER_HOST = '''import sys
sys.path.insert(0, sys.argv[1])
import module_ctypes as module
q = module.flip(module.Point(1.0, 2.0))
points = (module.Point * 2)(module.Point(1.0, 2.0), module.Point(3.0, 4.0))
module.scale(points, 2.0)
data = bytearray(b"abc")
module.clear(data)
try: module.clear(b"abc")
except TypeError as error: refused = str(error)
print(q.x, q.y, points[1].x, module.small(-3, 4, True, 5, 9), module.total([1, -2, 3], [10]), bytes(data), module.is_even(4), module.total([], []))
print(refused)
'''

ERRORS_HOST = '''import sys
sys.path.insert(0, sys.argv[1])
import module_ctypes as module
print(module.parse_number(b"420"), module.verify(bytearray(b"7")), module.even(4))
span = module.measure(b"hey")
print(span.count, span.first, span.half)
for call, argument in ((module.parse_number, b"4x"), (module.parse_number, b""), (module.verify, b"1234567890123"), (module.even, -1)):
    try: call(argument)
    except module.CrankError as error: print(type(error).__name__, error.code, error.name, error)
print(module.ParseError.TooLarge, issubclass(module.DigitError, module.CrankError))
'''
POINTERS = '''extern "C" type Node { value: i32, next: NullablePtr(Node), visit: CFn(fn(i32) -> i32), raw: NullableMutPtr(Opaque), last: NullablePtr(Leaf) }
extern "C" type Leaf { weight: f32 }

export extern "C" fn value_of(n: Node) -> i32 { return n.value }
export extern "C" fn bump(n: Node) -> Node { return Node { value: n.value + 1, next: n.next, visit: n.visit, raw: n.raw, last: n.last } }
'''

POINTERS_HOST = '''import ctypes, sys
sys.path.insert(0, sys.argv[1])
import module_ctypes as module
first, leaf = module.Node(value=7), module.Leaf(0.5)
second = module.Node(3, ctypes.pointer(first), last=ctypes.pointer(leaf))
second.visit = type(second.visit)(lambda n: n + 1)
print(module.value_of(second), second.next.contents.value, second.visit(4), second.raw, second.last.contents.weight, bool(first.next))
third = module.bump(second)
print(third.value, third.next.contents.value, third.visit(4), third.last.contents.weight, ctypes.addressof(third.next.contents) == ctypes.addressof(first))
'''
TEXT = '''import "base:c"
extern "C" type Row { label: NullablePtr(c.Char), cells: [4]i32, name: Ptr(c.Char) }
export extern "C" fn third(r: Row) -> i32 { return r.cells[2] }
export extern "C" fn same(r: Row) -> Row { return r }
'''

TEXT_HOST = '''import ctypes, sys
sys.path.insert(0, sys.argv[1])
import module_ctypes as module
text = ctypes.create_string_buffer(b"hi")
row = module.Row(None, (1, 2, 3, 4), ctypes.cast(text, ctypes.POINTER(ctypes.c_char)))
back = module.same(row)
print(module.third(row), bool(back.label), back.name[0], ctypes.string_at(back.name), list(back.cells), ctypes.sizeof(module.Row))
'''
TRAPS = 'export extern "C" fn pick(data: []u8, index: usize) -> u8 { return data[index] }\n'

TRAPS_HOST = '''import sys
sys.path.insert(0, sys.argv[1])
import module_ctypes as module
module.on_trap(lambda report: print(report.split(": ", 1)[1], flush=True))
print(module.pick(b"ab", 1), flush=True)
module.on_trap(None)
module.on_trap(lambda report: print(report.split(": ", 1)[1], flush=True))
module.pick(b"ab", 2)
print("not reached")
'''


def golden(write=False):
    """module_ctypes.py of the library of tests/test_c_export_errors.py, and the file that holds it.

    After a change to the generator, regenerate the file and read its diff:
    python -c "from tests.test_python_binding import golden; golden(write=True)"
    """
    from crank_lang.frontend.export_surface import python_binding
    from tests.test_export_surface import FIXTURES, emitter
    text, path = python_binding(emitter({'lib.crk': SOURCE}, 'lib.crk').surface), FIXTURES / 'errors.module_ctypes.txt'
    if write: path.write_text(text)
    return text, path


class GoldenText(unittest.TestCase):
    def test_module_ctypes_py_matches_the_golden_text(self):
        text, path = golden()
        self.assertEqual(text, path.read_text())


class BindingImport(unittest.TestCase):
    def test_find_the_first_adjacent_image_without_pathlib(self):
        source, _ = golden()
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work).resolve() / "module files"
            folder.mkdir()
            binding = folder / "module_ctypes.py"
            binding.write_text(source)
            if sys.platform != "win32":
                # Follow a symlink to the binding before looking for the library.
                alias = folder.parent / binding.name
                alias.symlink_to(binding)
                binding = alias
            for name in ("module.dll", "module.dylib", "module.so"):
                image = folder / name
                image.touch()
                with self.subTest(name=name), patch("ctypes.CDLL") as load, patch.dict(sys.modules, {"pathlib": None}):
                    exec(source, {"__file__": str(binding)})
                    load.assert_called_once_with(str(image))

    def test_missing_image_rejected_before_loading(self):
        source, _ = golden()
        with tempfile.TemporaryDirectory() as folder, patch("ctypes.CDLL") as load:
            with self.assertRaisesRegex(ImportError, "no module.so beside"):
                exec(source, {"__file__": str(Path(folder) / "module_ctypes.py")})
            load.assert_not_called()

    def test_scalar_client_omits_slice_helpers_and_calls_the_library(self):
        from crank_lang.frontend.export_surface import python_binding
        from tests.test_export_surface import emitter
        source = 'export extern "C" fn adjust(value: i32) -> i32 { return value + 1 }'
        binding = python_binding(emitter({"lib.crk": source}, "lib.crk").surface)
        with patch("ctypes.CDLL") as load, patch("os.path.isfile", return_value=True):
            namespace = {"__file__": __file__}
            exec(binding, namespace)
            for name in ("_slice", "_buffer_matches", "_check_slices"):
                self.assertNotIn(name, namespace)
            load.return_value.adjust.return_value = 41
            self.assertEqual(namespace["adjust"](40), 41)
            load.return_value.adjust.assert_called_once_with(40)

    def test_readonly_arguments_copy_contiguous_and_gather_strided_bytes(self):
        import ctypes
        binding, _ = golden()
        with patch("ctypes.CDLL"), patch("os.path.isfile", return_value=True):
            namespace = {"__file__": __file__}
            exec(binding, namespace)
        convert = namespace["_slice"]
        data = bytearray(b"012345")
        direct, count = convert(ctypes.c_ubyte, memoryview(data)[1:4], False)
        gathered, other = convert(ctypes.c_ubyte, memoryview(data)[::2], False)
        data[:] = b"abcdef"
        self.assertEqual((count, bytes(direct), other, bytes(gathered)), (3, b"123", 3, b"024"))
        self.assertEqual(convert(ctypes.c_ubyte, b"", False), (None, 0))
        borrowed, _ = convert(ctypes.c_ubyte, data, True)
        borrowed[0] = 65
        self.assertEqual(data, b"Abcdef")

    def test_path_export_keeps_its_public_name(self):
        from crank_lang.frontend.export_surface import python_binding
        from tests.test_export_surface import emitter
        source = 'export extern "C" fn Path(value: i32) -> i32 { return value }'
        binding = python_binding(emitter({"lib.crk": source}, "lib.crk").surface)
        self.assertIn("def Path_(value):", binding)


@unittest.skipUnless(CLANG, 'needs clang')
class PythonBinding(CExportTestCase):
    def call(self, library, host):
        self.build(library)
        self.assertTrue((self.out / 'module_ctypes.py').is_file())
        done = subprocess.run([sys.executable, self.source(host, 'host.py'), self.out], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.splitlines()

    def test_records_slices_and_small_integers_cross_the_border(self):
        self.assertEqual(self.call(BORDER, BORDER_HOST), [
            "2.0 1.0 6.0 6 12 b'\\x00\\x00\\x00' True 0", 'a mut slice needs a writable buffer, such as a bytearray'])

    def test_record_layout_is_checked_even_under_optimized_python(self):
        from crank_lang.frontend.export_surface import python_binding
        from tests.test_export_surface import emitter

        self.build(BORDER)
        surface = emitter({'main.crk': BORDER}, 'main.crk').surface
        point, = surface.records
        path = self.out / 'module_ctypes.py'

        def load(record, optimization):
            source = python_binding(surface._replace(records=(record,)))
            # Each interpreter releases the DLL before temporary directory cleanup on Windows.
            path.write_text(source + '\nprint(flip(Point(1, 2)).x)\n')
            flags = [('-' + 'O' * optimization)] if optimization else []
            return self.run_tool(sys.executable, '-E', *flags, path)

        for optimization in (0, 1, 2):
            module = load(point, optimization)
            self.assertEqual((module.returncode, module.stdout.strip()), (0, '2.0'), module.stderr)
            for record, problem in (
                    (point._replace(size=24), 'Point: size is 16, expected 24'),
                    (point._replace(alignment=4), 'Point: alignment is 8, expected 4'),
                    (point._replace(offsets=(0, 4)), r'Point\.y: offset is 8, expected 4')):
                with self.subTest(optimization=optimization, problem=problem):
                    failed = load(record, optimization)
                    self.assertNotEqual(failed.returncode, 0)
                    self.assertRegex(failed.stderr, 'ImportError: .*' + problem)

    def test_typed_slice_buffers_and_hidden_length_names(self):
        library = """error Bad { Empty }
export extern "C" fn write_first(data: mut []i32, data_len: i32, ctypes: i32) -> Bad!i32 {
    if data.len == 0 { fail Bad.Empty }
    data[0] = data_len
    return ctypes
}
export extern "C" fn read_first(data_len: i32, data: []i32) -> i32 {
    return data[0] + data_len
}
"""
        host = """import ctypes, sys
from array import array
sys.path.insert(0, sys.argv[1])
import module_ctypes as module
values = array("i", [11, 12, 13, 14])
print(module.write_first(memoryview(values)[1:3], data_len=72, ctypes_=99), list(values))
raw = bytearray(9)
view = memoryview(raw)[1:]
print(module.read_first(42, view))
for buf in (view, (ctypes.c_int32 * 2).from_buffer(raw, 1), memoryview(values)[::2]):
    try: module.write_first(buf, 77, 99)
    except (ValueError, TypeError) as error: print(type(error).__name__)
print(list(values), any(raw))
try: module.write_first(memoryview(values)[:0], 77, 99)
except module.Bad as error: print(error.name)
"""
        self.assertEqual(self.call(library, host), [
            "99 [11, 72, 13, 14]", "42", "ValueError", "ValueError", "TypeError",
            "[11, 72, 13, 14] False", "Empty"])

    def test_mutable_slice_ranges_are_exclusive_at_the_native_boundary(self):
        library = """export extern "C" fn mark(a: mut []u8, b: mut []u8) {
    for mut x in a { x = 1 }
    for mut x in b { x = 2 }
}
export extern "C" fn copy_first(src: []i32, _check_slices: mut []u8) {
    _check_slices[0] = src[0] as u8
}
export extern "C" fn twice(a: []i32, b: []i32) -> i32 { return a[0] + b[0] }
"""
        host = """import ctypes, sys
sys.path.insert(0, sys.argv[1])
import module_ctypes as module
data = bytearray(6)
view = memoryview(data)
words = (ctypes.c_int32 * 2)(3, 5)
tail = (ctypes.c_uint8 * 2).from_buffer(words, 6)
for call, a, b in ((module.mark, data, data),
                   (module.mark, view[3:], view[:4]),
                   (module.copy_first, words, tail)):
    try: call(a, b)
    except ValueError as error: print(error)
print(list(data), list(words), module.twice(words, words))
module.mark(view[:3], view[3:])
module.mark(view[1:1], view[4:])
print(list(data))
"""
        self.assertEqual(self.call(library, host), [
            "overlapping mutable slice arguments"] * 3 + [
            "[0, 0, 0, 0, 0, 0] [3, 5] 6", "[1, 1, 1, 2, 2, 2]"])

    def test_a_failed_call_raises_the_class_of_its_error_enum(self):
        self.assertEqual(self.call(SOURCE, ERRORS_HOST), [
            '420 None True', '3 104 0.5',
            'ParseError 2 BadDigit not a decimal digit', 'ParseError 1 Empty DigitError.Empty',
            'ParseError 3 TooLarge the number does not fit', 'DigitError 2 BadDigit not a decimal digit',
            '3 True'])

    def test_pointers_and_c_functions_have_their_types(self):
        self.assertEqual(self.call(POINTERS, POINTERS_HOST), ['3 7 5 None 0.5 False', '4 7 5 0.5 True'])

    def test_returned_records_keep_python_pointer_and_callback_owners_alive(self):
        library = POINTERS + """error Bad { Empty }
extern "C" type Box { nodes: [1]Node, _crank_keepalive: i32 }
export extern "C" fn checked(nodes: []Node) -> Bad!Box {
    if nodes.len == 0 { fail Bad.Empty }
    return Box { nodes: [1]Node { nodes[0] }, _crank_keepalive: 57 }
}
"""
        host = """import ctypes, gc, sys, weakref
sys.path.insert(0, sys.argv[1])
import module_ctypes as module

def call(mode):
    leaf = module.Leaf(2.5)
    callback = lambda n: n + 4
    node = module.Node(value=1, last=ctypes.pointer(leaf))
    node.visit = type(node.visit)(callback)
    if mode == "direct":
        result = module.bump(node)
    elif mode == "list":
        result = module.checked([node])
    elif mode == "iterator":
        result = module.checked(iter([module.bump(node)]))
    else:
        with memoryview(module.bump(node)) as view:
            result = module.checked(view)
    return result, weakref.ref(leaf), weakref.ref(callback)

for mode in ("direct", "list", "iterator", "view"):
    result, leaf, callback = call(mode)
    gc.collect()
    if leaf() is None or callback() is None:
        raise RuntimeError("expired owner in " + mode)
    if mode != "direct" and result._crank_keepalive != 57:
        raise RuntimeError("record field overwritten")
    node = result if mode == "direct" else result.nodes[0]
    print(node.last.contents.weight, node.visit(3))
    del node, result
    gc.collect()
    print(leaf() is None, callback() is None)
"""
        self.assertEqual(self.call(library, host), ['2.5 7', 'True True'] * 4)

    def test_text_pointers_and_array_fields(self):
        self.assertEqual(self.call(TEXT, TEXT_HOST), ["3 False b'h' b'hi' [1, 2, 3, 4] 32"])

    def test_the_host_takes_the_report_of_a_trap(self):
        self.build(TRAPS)
        done = subprocess.run([sys.executable, self.source(TRAPS_HOST, 'host.py'), self.out], capture_output=True, text=True)
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(done.stdout.splitlines(), ['98', 'error[R004]: Index 2 is outside 0..1'], done.stderr)

    def test_a_name_of_the_binding_itself_gives_way(self):
        host = 'import sys\nsys.path.insert(0, sys.argv[1])\nimport module_ctypes as module\nprint(module.ctypes_(4), module.find(5))\n'
        library = 'export extern "C" fn ctypes(n: i32) -> i32 { return n }\nexport extern "C" fn find(n: i32) -> i32 { return n + 1 }\n'
        self.assertEqual(self.call(library, host), ['4 6'])

    def test_the_private_name_of_an_export_gives_way_to_a_type(self):
        library = 'extern "C" type _get { x: i32 }\nexport extern "C" fn get(p: _get) -> i32 { return p.x }\n'
        self.assertEqual(self.call(library, 'import sys\nsys.path.insert(0, sys.argv[1])\nimport module_ctypes as module\nprint(module.get(module._get(5)))\n'), ['5'])

    def test_two_names_of_the_library_with_one_python_name_fail_the_build(self):
        found = self.build('export extern "C" fn ctypes(n: i32) -> i32 { return n }\nexport extern "C" fn ctypes_(n: i32) -> i32 { return n }\n', status=1)
        self.assertIn('error: main.crk:2: the export ctypes_ and the export ctypes would both be ctypes_ in module_ctypes.py: rename one of them', found)

    def test_a_code_with_the_name_of_a_class_attribute_gives_way(self):
        library = ('error Bad { names, args = "no arguments", messages }\n'
                   'export extern "C" fn get(n: i32) -> Bad!i32 {\n    if n == 1 { fail Bad.names }\n    if n == 2 { fail Bad.args }\n    return n\n}\n')
        host = ('import sys\nsys.path.insert(0, sys.argv[1])\nimport module_ctypes as module\n'
                'for n in (1, 2):\n    try: module.get(n)\n    except module.Bad as error: print(error.code, error.name, error, error.args)\n'
                'print(module.get(3), module.Bad.names_, module.Bad.args_, module.Bad.messages_)\n')
        self.assertEqual(self.call(library, host), ["1 names Bad.names ('Bad.names',)", "2 args no arguments ('no arguments',)", '3 1 2 3'])


if __name__ == '__main__': unittest.main()
