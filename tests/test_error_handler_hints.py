"""Help for common misuse of errors that carry data: a variant over the size limit, and the text of a result."""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT)]

from crank_lang.frontend.frontend import compile_source  # noqa: E402

# A digit parser whose failure says where it stopped and what it found there.
PARSER = """error ParseError { Empty = "empty input", Digit { FIELDS } = "not a digit" }

fn digit(bytes: []u8, at: AT) -> ParseError!u32 {
    if bytes.len == 0 { fail ParseError.Empty }
    let byte = bytes[INDEX]
    if byte < '0' or byte > '9' { fail ParseError.Digit { at: at, found: byte } }
    return (byte - '0') as u32
}

fn main() {}
"""


def parser(fields, at):
    index = "at" if at == "usize" else "at as usize"
    return PARSER.replace("FIELDS", fields).replace("AT", at).replace("INDEX", index)


def found(source, code): return [d for d in compile_source(source)[3] if d.code == code]


class TooLargeTests(unittest.TestCase):
    def hint(self, source):
        faults = found(source, "E310")
        self.assertEqual(len(faults), 1, faults)
        return faults[0]

    def test_a_position_as_usize_is_named_with_the_type_that_fits(self):
        fault = self.hint(parser("at: usize, found: u8", "usize"))
        self.assertEqual(fault.message, "The fields of Digit take 9 bytes; an error carries at most 8 for now")
        self.assertEqual(fault.hint, "Digit carries at: usize (8 bytes) + found: u8 (1 byte). "
                                     "Write at as u32 where the values fit, and the variant takes 5 bytes. "
                                     "Otherwise keep the larger details in a record that the caller passes as mut.")

    def test_the_narrowed_program_is_accepted(self):
        self.assertEqual(found(parser("at: u32, found: u8", "u32"), "E310"), [])

    def test_every_wide_integer_is_named_when_narrowing_all_of_them_fits(self):
        fault = self.hint('error Span { Bad { line: usize, shift: i64 } = "bad span" }\nfn main() {}\n')
        self.assertIn("line: usize (8 bytes) + shift: i64 (8 bytes)", fault.hint)
        self.assertIn("Write line and shift as i32 or u32 where the values fit, and the variant takes 8 bytes.", fault.hint)

    def test_no_narrowing_is_offered_when_it_would_not_fit(self):
        for fields in ("low: f64, high: f64", "a: u64, b: u64, c: u64", "at: u32, wanted: u32, found: u8"):
            with self.subTest(fields):
                fault = self.hint(f'error Range {{ Out {{ {fields} }} = "out of range" }}\nfn main() {{}}\n')
                self.assertNotIn("Write ", fault.hint)
                self.assertTrue(fault.hint.startswith("Out carries "), fault.hint)
                self.assertTrue(fault.hint.endswith("Keep the larger details in a record that the caller passes as mut."), fault.hint)


class TextOfAResultTests(unittest.TestCase):
    def test_the_text_of_a_result_points_to_catch(self):
        source = parser("at: u32, found: u8", "u32").replace(
            "fn main() {}", 'fn main() {\n    print(error_message(digit("4x", 1)))\n}')
        faults = found(source, "E103")
        self.assertEqual(len(faults), 1, compile_source(source)[3])
        self.assertTrue(faults[0].message.startswith("error_message expects an error enum value, found "), faults[0].message)
        self.assertEqual(faults[0].hint, "This is a result that may hold a value, not the error. "
                                         "Handle it with catch |e| { ... } and call error_message(e) in the handler.")

    def test_the_text_of_the_caught_error_is_accepted(self):
        source = parser("at: u32, found: u8", "u32").replace(
            "fn main() {}", 'fn main() {\n    let value = digit("4x", 1) catch |why| {\n'
                            '        print(error_name(why), error_message(why))\n        return\n    }\n    print(value)\n}')
        self.assertEqual(compile_source(source)[3], [])


if __name__ == "__main__":
    unittest.main()
