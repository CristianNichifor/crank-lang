"""Count variant visits during body checking and compare with linear lookup."""
from pathlib import Path
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Checker, Node, Ty, compile_source


def linear(checker, declaration, name):
    return next(((i + 1, v) for i, v in enumerate(declaration.children) if v.value == name), None)


class CountedVariants(list):
    visits = 0

    def __iter__(self):
        for variant in super().__iter__():
            self.visits += 1
            yield variant


class EnumConstructors(unittest.TestCase):
    def checked(self, source, lookup, enum="Word"):
        bodies = Checker.bodies
        variants = CountedVariants()

        def counted(checker):
            declaration = checker.records[enum]
            original = declaration.children
            variants.extend(original)
            declaration.children = variants
            try:
                yield from bodies(checker)
            finally:
                declaration.children = original

        with patch.object(Checker, "bodies", counted), patch.object(Checker, "constructor_variant", lookup):
            program, _, checker, errors = compile_source(source)
        self.assertIsNone(checker._enum_tags)
        return program.dump(), [(e.code, e.message, e.hint, e.token.start) for e in errors], variants.visits

    def test_formatter_words(self):
        words = Path(__file__).resolve().parents[1] / "applications/formatter/syntax/words.crk"
        source = words.read_text().partition("\n")[2]
        before, errors, old = self.checked(source, linear)
        after, found, new = self.checked(source, Checker.constructor_variant)
        self.assertEqual(errors, [])
        self.assertEqual((before, errors), (after, found))
        self.assertLess(new * 5, old)

    def test_invalid_variants_and_recovery(self):
        for fields, call, code in (
            ("First, Other", "Word.Missing", "E190"),
            ("First(i32), Other", "Word.First", "E190"),
            ("First, First(i32)", "Word.First", "E104"),
        ):
            with self.subTest(call=call, fields=fields):
                source = f"enum Word {{ {fields} }}\nfn read() -> Word {{ return {call} }}"
                reference = self.checked(source, linear)
                current = self.checked(source, Checker.constructor_variant)
                self.assertEqual(current[:2], reference[:2])
                self.assertEqual([d[0] for d in current[1]], [code])

    def test_replaced_reordered_and_symbolic_variants_read_live_nodes(self):
        checker = Checker(Node("program", None))
        checker._enum_tags = {}
        first = Node("variant", None, "First")
        item = Node("variant", None, "Item", attrs={"type": Ty("i32")})
        word = checker.records["Word"] = Node("enum", None, "Word", [first, item])
        self.assertEqual(checker.constructor_variant(word, "Item"), (2, item))
        word.children.reverse()
        self.assertEqual(checker.constructor_variant(word, "Item"), (1, item))
        replacement = Node("variant", None, "Item", attrs={"type": Ty("bool")})
        word.children = [first, replacement]
        self.assertIs(checker.constructor_variant(word, "Item")[1], replacement)
        word.children[1] = item
        self.assertIs(checker.constructor_variant(word, "Item")[1], item)
        symbolic = Node("enum", None, "Word", [replacement])
        self.assertEqual(checker.constructor_variant(symbolic, "Item"), (1, replacement))
        word.children.pop()
        self.assertIsNone(checker.constructor_variant(word, "Item"))
        word.children = [first, first, item]
        self.assertEqual(checker.constructor_variant(word, "First"), (1, first))
        word.children.pop()
        self.assertIsNone(checker.constructor_variant(word, "Item"))
