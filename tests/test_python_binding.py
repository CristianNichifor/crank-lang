"""module.py: the exports of a native library called from Python through ctypes."""
import subprocess
import sys
import unittest

from tests.test_c_export_errors import SOURCE
from tests.test_c_exports import BORDER, CLANG, CExportTestCase

BORDER_HOST = '''import importlib.util, sys
spec = importlib.util.spec_from_file_location("binding", sys.argv[1] + "/module.py")  # import module would take module.so as an extension
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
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

ERRORS_HOST = '''import importlib.util, sys
spec = importlib.util.spec_from_file_location("binding", sys.argv[1] + "/module.py")  # import module would take module.so as an extension
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
print(module.parse_number(b"420"), module.verify(bytearray(b"7")), module.even(4))
span = module.measure(b"hey")
print(span.count, span.first, span.half)
for call, argument in ((module.parse_number, b"4x"), (module.parse_number, b""), (module.verify, b"1234567890123"), (module.even, -1)):
    try: call(argument)
    except module.CrankError as error: print(type(error).__name__, error.code, error.name, error)
print(module.ParseError.TooLarge, issubclass(module.DigitError, module.CrankError))
'''


@unittest.skipUnless(CLANG, 'needs clang')
class PythonBinding(CExportTestCase):
    def call(self, library, host):
        self.build(library)
        self.assertTrue((self.out / 'module.py').is_file())
        done = subprocess.run([sys.executable, self.source(host, 'host.py'), self.out], capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.splitlines()

    def test_records_slices_and_small_integers_cross_the_border(self):
        self.assertEqual(self.call(BORDER, BORDER_HOST), [
            "2.0 1.0 6.0 6 12 b'\\x00\\x00\\x00' True 0", 'a mut slice needs a writable buffer, such as a bytearray'])

    def test_a_failed_call_raises_the_class_of_its_error_enum(self):
        self.assertEqual(self.call(SOURCE, ERRORS_HOST), [
            '420 None True', '3 104 0.5',
            'ParseError 2 BadDigit not a decimal digit', 'ParseError 1 Empty DigitError.Empty',
            'ParseError 3 TooLarge the number does not fit', 'DigitError 2 BadDigit not a decimal digit',
            '3 True'])


if __name__ == '__main__': unittest.main()
