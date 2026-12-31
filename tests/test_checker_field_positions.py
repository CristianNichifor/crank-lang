"""Member checking uses the positions collected during declaration validation."""
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Checker, Node, Ty, compile_source


def linear(checker, declaration, name):
    return next((field for field in declaration.children if field.value == name), None)


class Fields(list):
    visits = 0

    def __iter__(self):
        for item in super().__iter__():
            self.visits += 1
            yield item

    def __getitem__(self, index):
        self.visits += 1
        return super().__getitem__(index)


class FieldPositions(unittest.TestCase):
    def checked(self, source, lookup):
        check = Checker.check_program
        counts = []

        def observed(checker):
            declaration = next(n for n in checker.program.children if n.kind == "type")
            original = declaration.children
            declaration.children = fields = Fields(original)
            try:
                return check(checker)
            finally:
                declaration.children = original
                counts.append(fields.visits)

        with patch.object(Checker, "check_program", observed), patch.object(Checker, "record_field", lookup):
            program, _, checker, errors = compile_source(source)
        self.assertEqual(checker._field_positions, {})
        return program.dump(), [(e.code, e.message, e.hint, e.token.start) for e in errors], sum(counts)

    def test_formatter_token_positions(self):
        # The formatter's six-field token shape with local scalar tags.
        source = """type Token { kind: u8, word: u8, spaced: bool, start: usize, end: usize, line: usize }
fn scan(t: Token) -> usize {
    mut n: usize = 0
""" + "    n += t.end - t.start + t.line\n" * 24 + "    return n\n}\n"
        before, errors, old = self.checked(source, linear)
        after, found, new = self.checked(source, Checker.record_field)
        self.assertEqual(errors, [])
        self.assertEqual((before, errors), (after, found))
        self.assertEqual(old - new, 24 * ((5 - 1) + (4 - 1) + (6 - 1)))

    def test_missing_duplicate_and_stored_view_fields(self):
        for fields, body, code in (
            ("value: i32", "t.velue = 2", "E107"),
            ("value: i32, value: bool", "t.value = 2", "E104"),
            ("data: []i32", "t.data[0] = 2", "E245"),
            ("data: mut []i32", "t.data[0] = 2", None),
        ):
            with self.subTest(fields=fields):
                source = f"type Row {{ {fields} }}\nfn write(t: mut Row) {{ {body} }}"
                reference = self.checked(source, linear)
                current = self.checked(source, Checker.record_field)
                self.assertEqual(current[:2], reference[:2])
                self.assertEqual([d[0] for d in current[1]], [code] if code else [])

    def test_positions_follow_live_fields_and_reject_stale_slots(self):
        checker = Checker(Node("program", None))
        left = Node("field", None, "left")
        right = Node("field", None, "right", attrs={"type": Ty("i32")})
        row = Node("type", None, "Row", [left, right])
        checker._field_positions["Row"] = row.children, {"left": 0, "right": 1}
        new = Node("field", None, "right", attrs={"type": Ty("bool")})
        row.children[1] = new
        self.assertIs(checker.record_field(row, "right"), new)
        row.children.reverse()
        self.assertIs(checker.record_field(row, "left"), left)
        row.children.pop()
        self.assertIsNone(checker.record_field(row, "left"))
        applied = Node("type", None, "Row", [right])
        self.assertIs(checker.record_field(applied, "right"), right)
