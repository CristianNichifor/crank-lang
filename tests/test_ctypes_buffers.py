"""Real Python client for both Windows LLP64 and POSIX LP64 native libraries."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.backend import build
from tools.checks.conformance import checked


SOURCE = '''extern "C" type Pair { first: i32, second: i32 }

export extern "C" fn set_pairs(data: mut []Pair) {
    for mut item in data { item.second = -3 }
}

export extern "C" fn set32(data: mut []i32) -> usize {
    for mut item in data { item = -7 }
    return data.len
}

export extern "C" fn set64(data: mut []i64) -> usize {
    for mut item in data { item = -9 }
    return data.len
}

export extern "C" fn count32(data: []i32) -> usize { return data.len }
'''

CLIENT = '''from array import array
import ctypes
import sys
import module_ctypes as library

# C long changes width between LLP64 and LP64. Match its actual representation.
data = array("l", [11, 12])
target, wrong, value = ((library.set32, library.set64, -7) if data.itemsize == 4
                        else (library.set64, library.set32, -9))
print(target(data), list(data) == [value, value])
print(target(memoryview(data)), target((ctypes.c_long * 2)()))
def refuse(call, values):
    before = bytes(values)
    try: call(values)
    except TypeError:
        if bytes(values) != before: raise RuntimeError("modified rejected buffer")
    else: raise RuntimeError("accepted incompatible buffer")

refuse(wrong, data)
refuse(library.set32, array("q", [3, 5]))
refuse(library.set64, array("i", [3, 5]))
refuse(library.set32, array("I", [3, 5]))
refuse(library.set32, array("f", [3, 5]))
refuse(library.count32, memoryview(array("q", [3, 5])))
swapped = ctypes.c_int32.__ctype_be__ if sys.byteorder == "little" else ctypes.c_int32.__ctype_le__
refuse(library.set32, (swapped * 2)(3, 5))
pairs = (library.Pair * 2)()
library.set_pairs(memoryview(pairs))
print(pairs[0].second, pairs[1].second)
refuse(library.set_pairs, array("q", [3, 5]))
raw = bytearray(8)
print(library.set32(raw), library.count32(bytes(raw)), library.set64(memoryview(raw).cast("B")))
'''


@unittest.skipUnless(shutil.which("clang"), "requires Clang")
class CtypesBufferTests(unittest.TestCase):
    def test_typed_buffers_must_match_the_native_element_representation(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "numbers.crk"
            source.write_text(SOURCE)
            build(checked(source), folder, target="native", native_artifact="shared")
            # Leave DLL loading to a child so teardown can remove the library on Windows.
            result = subprocess.run([sys.executable, "-c", CLIENT], cwd=folder, capture_output=True,
                                    text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.splitlines(), ["2 True", "2 2", "-3 -3", "2 2 1"])
