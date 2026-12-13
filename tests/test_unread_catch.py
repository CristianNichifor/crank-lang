"""A caught error that its handler does not read costs nothing on any backend."""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from crank_lang.frontend.frontend import Fault  # noqa: E402
from crank_lang.frontend.modules import compile_path  # noqa: E402
from crank_lang.tooling import source_fixes  # noqa: E402

PROGRAM = """error Error {{ Odd = "odd" }}
fn half(n: i32) -> Error!i32 {{
    if n % 2 == 1 {{ fail Error.Odd }}
    return n / 2
}}

fn quarter(n: i32) -> i32 {{
    let first = half(n) catch {0}
    return first
}}

fn main() {{ print(quarter(4), quarter(3)) }}
"""


class UnreadCatchTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "program.crk"

    def compiled(self, handler):
        text = PROGRAM.format(handler)
        self.path.write_text(text)
        found = source_fixes.compile_text(self.path, text)
        self.assertIsNone(found.fault)
        return found

    def codes(self, handler):
        self.path.write_text(PROGRAM.format(handler))
        try: return [d.code for d in compile_path(self.path)[2]]
        except Fault as fault: return [fault.diagnostic.code]

    def test_unread_error_emits_what_the_short_form_does(self):
        short, unread = self.compiled("return -1"), self.compiled("|_e| { return -1 }")
        self.assertEqual(unread.c, short.c)
        self.assertEqual(unread.direct, short.direct)

    def test_an_error_that_is_read_stays(self):
        short, read = self.compiled("return -1"), self.compiled("|e| { return error_message(e).len as i32 }")
        self.assertNotEqual(read.c, short.c)
        self.assertNotEqual(read.direct, short.direct)

    def test_the_binding_is_still_checked(self):
        self.assertEqual(self.codes("|e| { let e = 1 return 0 }"), ["E104"])
        self.assertEqual(self.codes("|_e| { print(1) }"), ["E314"])
        self.assertEqual(self.codes("|e| { return -1 }\n    print(e)"), ["E314"])


if __name__ == "__main__":
    unittest.main()
