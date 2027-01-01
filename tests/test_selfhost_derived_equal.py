"""Source projection of Equal implementations after Python trait expansion."""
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
        for source in ('impl Equal for Missing from fields', 'impl Equal for A', 'impl Equal for A from',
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
                             ('impl Equal for Item {}', '{'),
                             ('impl Equal for Item(T) from fields', '(')):
            with self.subTest(suffix=suffix):
                source = 'type Item {} ' + suffix
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual((error[0], int(error[2])), ('E900', source.rindex(stop)))
