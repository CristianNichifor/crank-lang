"""E402 for a generic distinct type and E220 for trait parameters show a supported form."""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))

from crank_lang.frontend.frontend import Fault, compile_source  # noqa: E402
from crank_lang.frontend.distinct_types import generic_examples  # noqa: E402
from crank_lang.frontend.traits import parameter_example  # noqa: E402

MAIN = "\nfn main() { print(1) }\n"


def found(source):
    """The diagnostics of a source, whether the parser raised them or the checker listed them."""
    try:
        diagnostics = compile_source(source)[3]
    except Fault as error:
        diagnostics = error.diagnostics
    return list(diagnostics)


def errors(source):
    return [(d.code, d.message) for d in found(source) if d.code.startswith("E")]


class GenericDistinctTypeTests(unittest.TestCase):
    def refusal(self):
        diagnostics = found("distinct type Meters(comptime T: Type) = T" + MAIN)
        self.assertEqual([d.code for d in diagnostics][:1], ["E402"])
        return diagnostics[0]

    def test_the_message_and_the_first_advice_are_unchanged(self):
        diagnostic = self.refusal()
        self.assertEqual(diagnostic.message, "Generic distinct types are not supported yet")
        self.assertTrue(diagnostic.hint.startswith("Declare one distinct type per base."))

    def test_the_hint_shows_both_supported_forms_under_the_written_name(self):
        hint = self.refusal().hint
        per_base, record = generic_examples("Meters")
        self.assertEqual(per_base, "distinct type MetersU64 = u64")
        self.assertEqual(record, "type Meters(comptime T: Type) { value: T }")
        self.assertIn(per_base, hint)
        self.assertIn(record, hint)

    def test_the_suggested_forms_compile(self):
        per_base, record = generic_examples("Meters")
        source = f"""{per_base}
{record}

fn main() {{
    let near = MetersU64.wrap(3)
    let far = Meters(u64) {{ value: 4 }}
    print(MetersU64.unwrap(near) + far.value)
}}
"""
        self.assertEqual(errors(source), [])

    def test_a_base_that_is_refused_keeps_its_own_hint(self):
        diagnostics = found("distinct type Name = []u8" + MAIN)
        self.assertEqual([d.code for d in diagnostics][:1], ["E402"])
        self.assertNotIn("For example", diagnostics[0].hint)


class TraitParameterTests(unittest.TestCase):
    def refusal(self, head):
        diagnostics = found(f"trait {head} {{ fn read(self: ref Self) -> i32 }}" + MAIN)
        self.assertEqual([d.code for d in diagnostics][:1], ["E220"])
        self.assertEqual(diagnostics[0].message,
                         "Malformed trait declaration: trait parameters are not supported yet")
        return diagnostics[0]

    def test_parameters_are_answered_with_an_associated_type_under_the_written_name(self):
        example = parameter_example("Read")
        self.assertEqual(example, "trait Read { type Item; fn read(self: ref Self) -> Item }")
        for head in ("Read(comptime T: Type)", "Read<T>", "Read[T]"):
            with self.subTest(head=head):
                hint = self.refusal(head).hint
                self.assertIn("associated type", hint)
                self.assertIn(example, hint)

    def test_another_malformed_head_gets_no_example(self):
        self.assertEqual(self.refusal("Read = Other").hint, "")

    def test_the_suggested_form_compiles(self):
        source = f"""module main

{parameter_example("Read")}

type Source {{ number: i32 }}

impl Read for Source {{
    fn read(self: ref Source) -> i32 {{ return self.number }}
}}

fn extract(source: ref Source) -> Source.Item {{
    let value: Source.Item = Read.read(source)
    return value
}}

fn main() {{
    let source = Source {{ number: 42 }}
    print(extract(ref source))
}}
"""
        self.assertEqual(errors(source), [])


if __name__ == "__main__":
    unittest.main()
