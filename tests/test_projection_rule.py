"""The projection rule runs for marked projections only and asks each question once.

Checker.expr calls check_projection only for a node marked as a projection of an
owning element or of a borrowed place, and check_projection classifies the
projected type once. Neither may change a verdict, so each is compared where it
happens with the rule written as its two independent conditions: every call of
check_projection must reach the verdict of that reference, and every expression
that expr accepts without a call must be accepted by it too. The rejections
also pin their code, message and place.
"""
from pathlib import Path
import unittest
from unittest.mock import patch

from crank_lang.frontend import frontend
from crank_lang.frontend.frontend import Checker, Fault, compile_source
from crank_lang.frontend.modules import compile_path

FIXTURES = Path(__file__).parent / 'pass'
VIEWED = {'array', 'buffer', 'slice'}
OWNING = 'Owning buffer elements expose only read-only scalar projections'
BORROWED = 'A borrowed aggregate requires a projection or a read-only view'

HEAD = '''import "base:mem"

error Error { include mem.Error }

type Vec { x: i32, y: i32 }
type Row { id: i32, at: Vec, bytes: Buffer(u8) }
type Table { rows: Buffer(Row), origin: Vec }

fn take(row: Row) {}
fn sum(v: Vec) -> i32 { return v.x + v.y }
fn total(bytes: []u8) -> usize { return bytes.len }

fn visit(rows: mut Buffer(Row), tables: ref Buffer(Table)) -> Error!i32 {
    mut seen = 0
'''
TAIL = '''
    return seen
}
'''
ACCEPTED = '''    for row in rows {
        let id = row.id
        let at = row.at
        seen += id + sum(at) + sum(row.at)
        for byte in row.bytes { seen += byte as i32 }
        seen += total(row.bytes) as i32
    }
    let first = rows[0].at
    seen += sum(first) + rows[0].id
    for table in tables {
        let origin = table.origin
        let nested = table.rows[0].at
        seen += sum(origin) + sum(nested) + table.rows[0].id
        for row in table.rows { seen += row.id }
    }
    let row = mut rows[0]
    row.id = seen
    row.at = Vec { x: 1, y: 2 }'''
# statement, message, line and column of the rejected place.
REJECTED = [
    ('for row in rows { let leaked = row }', BORROWED, 15, 36),
    ('for row in rows { take(row) }', BORROWED, 15, 28),
    ('for row in rows { let bytes = row.bytes }', BORROWED, 15, 39),
    ('let whole = rows[0]', OWNING, 15, 21),
    ('let bytes = rows[0].bytes', OWNING, 15, 25),
    # Marked both ways: the owning element is reported.
    ('for table in tables { let row = table.rows[0] }', OWNING, 15, 47),
    ('for table in tables { let rows = table.rows }', BORROWED, 15, 44),
]


def reference(checker, n, ty, readonly_slice=False, owning_ok=False):
    """The message the rule gives, each condition evaluated in full on its own."""
    if ty.name in frontend._SCALAR_NAMES or ty.name in checker.generics:
        return None
    viewed = readonly_slice and ty.name in VIEWED
    if (n.attrs.get('owning_element_projection') and not owning_ok and not viewed
            and not checker.plain_value(ty)):
        return OWNING
    if (n.attrs.get('borrowed_projection') and not viewed
            and not (owning_ok and n.attrs.get('alias_mut'))
            and not (n.attrs.get('alias_mut') and not checker.owns_value(ty))
            and not checker.plain_value(ty) and not checker.derived_equal()):
        return BORROWED
    return None


class Audit:
    """Compares every projection verdict of one compilation with the reference."""

    def __init__(self):
        self.mismatches = []
        self.expressions = self.calls = self.rejections = self.unmarked_accepted = 0
        self.twice_marked_plain = 0
        self.most_classifications = 0
        self.inside = False
        self.classifications = 0

    def __enter__(self):
        audit = self
        check, expr, plain = Checker.check_projection, Checker.expr, Checker.plain_value

        def check_projection(self, n, ty, readonly_slice=False, owning_ok=False):
            expected = reference(self, n, ty, readonly_slice, owning_ok)
            audit.calls += 1
            if (n.attrs.get('owning_element_projection') and n.attrs.get('borrowed_projection') and not owning_ok
                    and ty.name not in frontend._SCALAR_NAMES and self.plain_value(ty)):
                audit.twice_marked_plain += 1
            audit.inside, audit.classifications = True, 0
            found = place = None
            try:
                check(self, n, ty, readonly_slice, owning_ok)
            except Fault as fault:
                found, place = fault.diagnostic.message, fault.diagnostic.token
                audit.rejections += 1
                raise
            finally:
                audit.inside = False
                audit.most_classifications = max(audit.most_classifications, audit.classifications)
                if found != expected or (found is not None and place is not n.token):
                    audit.mismatches.append((n.kind, n.token.line, n.token.col, expected, found))

        def plain_value(self, ty):
            if audit.inside:
                audit.classifications += 1
            return plain(self, ty)

        def checked_expr(self, n, projection_base=False, readonly_slice=False):
            ty = expr(self, n, projection_base, readonly_slice)
            audit.expressions += 1
            if not projection_base:
                marked = 'owning_element_projection' in n.attrs or 'borrowed_projection' in n.attrs
                audit.unmarked_accepted += not marked
                expected = reference(self, n, ty, readonly_slice)
                if expected is not None:
                    audit.mismatches.append((n.kind, n.token.line, n.token.col, expected, 'accepted by expr'))
            return ty

        self.patches = [patch.object(Checker, 'check_projection', check_projection),
                        patch.object(Checker, 'plain_value', plain_value),
                        patch.object(Checker, 'expr', checked_expr)]
        for item in self.patches:
            item.start()
        return self

    def __exit__(self, *exc):
        for item in reversed(self.patches):
            item.stop()


def audited(source):
    with Audit() as audit:
        diagnostics = compile_source(source)[3]
    return audit, diagnostics


def scalar_program(statements):
    body = '\n'.join(f'    let v{i} = a * b + {i}' for i in range(statements))
    return f'fn mix(a: i32, b: i32) -> i32 {{\n{body}\n    return v0\n}}\n'


class ProjectionRuleTests(unittest.TestCase):
    def test_accepted_projections_match_the_reference_at_every_call(self):
        audit, diagnostics = audited(HEAD + ACCEPTED + TAIL)
        self.assertEqual(diagnostics, [])
        self.assertEqual(audit.mismatches, [])
        self.assertEqual(audit.rejections, 0)
        self.assertGreater(audit.calls, 0)
        self.assertGreater(audit.unmarked_accepted, 0)

    def test_a_value_marked_both_ways_is_classified_once(self):
        audit, diagnostics = audited(HEAD + ACCEPTED + TAIL)
        self.assertEqual(diagnostics, [])
        self.assertGreater(audit.twice_marked_plain, 0)
        self.assertEqual(audit.most_classifications, 1)

    def test_unmarked_expressions_add_no_projection_calls(self):
        small, large = (audited(scalar_program(count))[0] for count in (20, 40))
        self.assertEqual((small.mismatches, large.mismatches), ([], []))
        self.assertEqual(large.calls, small.calls)
        self.assertEqual(large.expressions - small.expressions, 20 * (small.expressions // 20))
        self.assertGreater(large.unmarked_accepted, small.unmarked_accepted)

    def test_rejections_keep_code_message_and_place(self):
        for statement, message, line, column in REJECTED:
            with self.subTest(statement=statement):
                audit, diagnostics = audited(HEAD + '    ' + statement + TAIL)
                self.assertEqual(audit.mismatches, [])
                self.assertEqual(audit.rejections, 1)
                found = [(d.code, d.message, d.token.line, d.token.col) for d in diagnostics]
                self.assertEqual(found, [('E122', message, line, column)])

    def test_existing_programs_match_the_reference_at_every_call(self):
        for name in ('borrowed-access-exits', 'borrowed-access-origins', 'borrowed-access-lifetimes',
                     'traits-derived-order'):
            with self.subTest(file=name), Audit() as audit:
                diagnostics = compile_path(FIXTURES / f'{name}.crk')[2]
                self.assertEqual(diagnostics, [])
                self.assertEqual(audit.mismatches, [])
                self.assertGreater(audit.calls, 0)


if __name__ == '__main__':
    unittest.main()
