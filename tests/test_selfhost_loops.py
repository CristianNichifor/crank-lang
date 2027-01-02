"""Collection and range loop parity in the bounded Crank parser."""
import unittest

from tests import test_selfhost_parser as parser
from tools.checks.selfhost_trees import _flat_tree, _python_tree


class LoopTests(unittest.TestCase):
    parse_worker = parser.SelfhostParserTests.parse_worker
    assert_matches_frontend = parser.SelfhostParserTests.assert_matches_frontend

    def test_driver_bodies_through_their_reporting_loops(self):
        for file in ('driver.crk', 'parser-driver.crk', 'project-driver.crk'):
            with self.subTest(file=file):
                source = (parser.ROOT / 'selfhost' / file).read_text()
                prefix, boundary, _ = source.partition('fn main(')
                self.assertTrue(boundary)
                self.assertIn('for ', prefix)
                self.assert_matches_frontend(prefix, steps=2000000, timeout=60)

    def test_collections_ranges_and_loop_transfers(self):
        for body in (
            'for item in items {} for mut n in rows[lo..hi] { n.count += 1 };',
            'for i in low() + 1..items.len { if items[i].ok { continue } report(i) }',
            'for i in 0..=last { for j in i..last { if i == j {break;} sum += i + j } }',
            'for // name\r\n n in lo .. // bound\n = hi {continue; show(n)}',
            'while ok { if done {break} continue\n step() }',
        ):
            with self.subTest(body=body):
                self.assert_matches_frontend('fn f(){' + body + '}', steps=500000)

    def test_bad_headers_keep_python_token_positions(self):
        for header in ('for mut x in 0..end', 'for mut x in lo..=hi', 'for x items',
                       'for fail in items', 'for x in', 'for x in lo..', 'for x in lo..=',
                       'for 7 in list', 'for x in 0b2..3'):
            source = 'fn f(){' + header + ' {}}'
            with self.subTest(source=source):
                _, diagnostic = _python_tree(source)
                self.assertIsNotNone(diagnostic)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual((error[0], int(error[2]), int(error[3])),
                                 (diagnostic.code, diagnostic.token.start, diagnostic.token.end))

    def test_range_bounds_and_body_use_existing_depth_budget(self):
        outer = 'fn f(){' + 'if ok {' * 22
        end = '}' * 23
        self.assert_matches_frontend(outer + 'for i in 0..end {break}' + end, steps=500000)
        for loop, token in (('for i in 0..(end) {}', 'end'), ('for n in items { return n }', 'n }')):
            source = outer + loop + end
            with self.subTest(loop=loop):
                run = self.parse_worker(source, steps=500000)
                self.assertEqual(run.returncode, 0, run.stderr)
                _, error = _flat_tree(source, run.stdout)
                self.assertEqual((error[0], int(error[2])), ('E003', source.index(token)))
