"""Source projection of derived comparisons after Python trait expansion."""
import unittest

from crank_lang.frontend.frontend import Parser
from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree, canonical_tree


class DerivedEqualTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_aggregate_records_and_forward_declarations(self):
        source = (parser.ROOT / 'examples' / 'direct-aggregates.crk').read_text()
        records = [line for line in source.splitlines() if line.startswith(('type Item ', 'type Empty ',
                   'impl Equal for Item ', 'impl Equal for Empty '))]
        self.assertEqual(len(records), 4)
        self.assert_matches_frontend('\n'.join(records))
        self.assert_matches_frontend('impl // comment\r\n Equal for Row from fields; pub type Row { id:i32 } '
                                     'error Code { Bad } impl Equal for Code from fields')

    def test_checker_report_ordering_keeps_the_trait_path(self):
        source = (parser.ROOT / 'applications/type_checker/checker/report.crk').read_text()
        self.assert_matches_frontend(source[:source.index('fn add(')])
        source = ('impl Ord // qualifier\n .Ordered for Rank from fields; '
                  'type Rank { start:u32 } impl Ordered for Rank from fields')
        self.assert_matches_frontend(source)
        frontend = Parser(source)
        root = frontend.program()
        self.assertFalse(frontend.diagnostics)
        for _, _, _, methods in root.attrs['pending_impls']:
            methods[0].children[:] = [object()]
        self.assertEqual([item[2] for item in canonical_tree(root)[-1] if item[0] == 'derived_ordered'],
                         [('Ord.Ordered', 'Rank'), ('Ordered', 'Rank')])

    def test_projection_never_traverses_the_generated_method_body(self):
        frontend = Parser('type Item { id:i32 } impl Equal for Item from fields')
        root = frontend.program()
        self.assertFalse(frontend.diagnostics)
        method = root.attrs['pending_impls'][0][3][0]
        self.assertTrue(method.attrs['from_fields'])
        method.children[:] = [object()]
        method.value = 'unrelated_generated_name'
        node = canonical_tree(root)[-1][-1]
        self.assertEqual((node[0], node[1][1], node[2:]), ('derived_equal', 'impl', ('Item', 0, ())))

    def test_invalid_declarations_match_python_diagnostics(self):
        for source in ('impl sort.Ordered for Missing from fields',
                       'type A {} impl sort.Ordered for A from fields impl sort.Ordered for A {}',
                       'distinct type A = u8 impl sort.Ordered for A from fields',
                       'impl Equal for Missing from fields', 'impl Equal for A', 'impl Equal for A from',
                       'type A {} impl Equal for A from field', 'impl Equal A from fields',
                       'impl Equal for fail from fields', 'context C {} impl Equal for C from fields',
                       'type A {} impl Equal for A from fields impl Equal for A from fields'):
            with self.subTest(source=source):
                _, diagnostic = _python_tree(source)
                self.assertIsNotNone(diagnostic)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                tree, error = _flat_tree(source, run.stdout)
                self.assertIsNone(tree)
                self.assertEqual((error[0], int(error[2]), int(error[3])),
                                 (diagnostic.code, diagnostic.token.start, diagnostic.token.end))

    def test_other_impl_forms_stay_outside_the_subset(self):
        for suffix, stop in (('impl Hash for Item from fields', 'impl'),
                             ('impl eq.Equal for Item from fields', 'impl'),
                             ('impl(comptime T: Type) Hash for Item(T) from fields', 'impl')):
            with self.subTest(suffix=suffix):
                source = 'type Item {} ' + suffix
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual((error[0], int(error[2])), ('E900', source.rindex(stop)))

    def test_checker_tagged_ids(self):
        source = (parser.ROOT / 'tests/pass/checker-tagged-ids.crk').read_text()
        expected, diagnostic = _python_tree(source)
        self.assertIsNone(diagnostic)
        run = self.parse_worker(source, steps=3000000, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        tree, error = _flat_tree(source, run.stdout)
        self.assertIsNone(error)
        self.assertEqual(tree, expected)
        declaration, = [item for item in tree[4] if item[0] == 'generic_derived_equal']
        self.assertEqual(declaration[2], ('Equal', 'Place(Tag)'))
        self.assertEqual([item[0] for item in declaration[4]], ['data_parameter'])

    def test_generic_derivation_is_distinct_from_an_empty_impl(self):
        source = ('pub distinct type ExprTag = u8 { wrap, unwrap } '
                  'type Slot(comptime T:Type) { align(8) tag: T } '
                  'impl(comptime Tag:Type) Equal for Slot(Tag) where Tag: Equal from fields')
        expected, diagnostic = _python_tree(source)
        self.assertIsNone(diagnostic)
        run = self.parse_worker(source, steps=500000)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(_flat_tree(source, run.stdout), (expected, None))
        changed = run.stdout.replace(b'N 241 ', b'N 151 ', 1)
        ordinary, error = _flat_tree(source, changed)
        self.assertIsNone(error)
        self.assertNotEqual(ordinary, expected)

    def test_generic_forward_targets_and_bound_order(self):
        self.assert_matches_frontend(
            'impl(comptime X:Type, comptime Y:Type) Equal for Pair(Y, X) where X: Equal, Y: Equal from fields; '
            'type Pair(comptime A:Type, comptime B:Type) { first: A, second: B } '
            'enum Entry(comptime T:Type) { Empty, Value(T) } '
            'impl(comptime U:Type) Equal for Entry(U) where U: Equal from fields',
            steps=500000)

    def test_invalid_derivations_report_the_source_member(self):
        names = ('traits-derived-describe-trait', 'traits-from-fields-not-derivable',
                 'traits-derived-generic-equal-concrete', 'traits-derived-mixed-fields',
                 'traits-from-fields-field-without-equal', 'traits-from-fields-variant-without-equal')
        sources = [(parser.ROOT / 'tests/reject' / (name + '.crk')).read_text() for name in names]
        sources.extend((
            'type A {} type B { x: []Buffer([2]A) } impl Equal for B from fields',
            'type A {} type B { x: mut []A } impl Equal for B from fields',
            'type A {} type B { x: ref A, y: A } impl Equal for B from fields',
            'impl Equal for B from fields enum B { X, Y { a: i32, b: A } } type A {}',
            'impl Wrong for A from fields type A {} fn malformed( {',
        ))
        for source in sources:
            with self.subTest(source=source):
                _, diagnostic = _python_tree(source)
                self.assertIsNotNone(diagnostic)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                tree, error = _flat_tree(source, run.stdout)
                self.assertIsNone(tree)
                token = diagnostic.token
                self.assertEqual((error[0], *map(int, error[2:])),
                                 (diagnostic.code, token.start, token.end, token.line, token.col))

    def test_derived_equal_leaves_other_types_to_checking(self):
        for source in (
            'type A {} type B { x: source.A, y: Unknown, z: ref A } impl Equal for B from fields',
            'type A {} type B { x: []A } impl Equal for B from fields impl eq.Equal for A {}',
            'type A {} type B { x: A } impl Equal for B from fields impl Equal for A from fields',
            'type A {} type B { x: A } impl Ordered for B from fields',
            'type T {} type B(comptime T: Type) { x:T } impl(comptime U:Type) Equal for B(U) from fields',
            'type Box(comptime T:Type) { x:T } enum B { X(Box(i32)) } impl Equal for B from fields',
        ):
            with self.subTest(source=source):
                self.assert_matches_frontend(source, steps=500000)

    def test_generic_targets_and_conflicts(self):
        declaration = 'type Item(comptime T:Type) { value: T } '
        derived = 'impl(comptime U:Type) Equal for Item(U) where U: Equal from fields '
        written = 'impl(comptime A:Type) Equal for Item(A) {} '
        for source in (derived, 'type Item {} ' + derived, declaration + 'impl Equal for Item from fields',
                       declaration + derived + derived, declaration + derived + written, declaration + written + derived,
                       declaration + derived.replace('Item(U)', 'Item(V)'),
                       declaration + derived.replace('where U:', 'where V:'),
                       declaration + derived.replace('from fields', 'from unknown')):
            with self.subTest(source=source):
                _, diagnostic = _python_tree(source)
                self.assertIsNotNone(diagnostic)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                tree, error = _flat_tree(source, run.stdout)
                self.assertIsNone(tree)
                self.assertEqual((error[0], *map(int, error[2:])),
                                 (diagnostic.code, diagnostic.token.start, diagnostic.token.end,
                                  diagnostic.token.line, diagnostic.token.col))
