"""Differential tests for the bounded flat-AST self-hosted parser worker."""
from pathlib import Path
import subprocess
import sys
import unittest

from frontend import Parser, lex


ROOT = Path(__file__).resolve().parents[1]
DRIVER = ROOT / 'selfhost' / 'parser-driver.uni'
FIXTURE = ROOT / 'tests' / 'fixtures' / 'selfhost-parser-input.uni'
KIND_NAMES = {
    1: 'program', 2: 'fn', 3: 'param', 4: 'bind', 5: 'return',
    6: 'literal', 7: 'literal', 8: 'name', 9: 'call', 10: 'prefix',
    11: 'binary', 12: 'assign', 13: 'if', 14: 'while', 15: 'block', 16: 'for',
    17: 'break', 18: 'continue',
}
TYPE_CODES = {
    'void': 11, 'i32': 1, 'i64': 2, 'u8': 3, 'u32': 4, 'u64': 5,
    'usize': 6, 'f32': 7, 'f64': 8, 'bool': 9, 'str': 10,
}


def _token_key(token):
    return (token.kind, token.text, token.start, token.end, token.line, token.col)


def _python_tree(source):
    parser = Parser(source)
    root = parser.program()
    if parser.diagnostics:
        return None, parser.diagnostics[0]
    tokens = parser.lossless

    def convert(node):
        kind, value = node.kind, None
        token = _token_key(node.token)
        type_code = 0
        children = []
        if kind == 'fn':
            value = (node.value, len(node.attrs['params']))
            type_code = TYPE_CODES[str(node.attrs['return'])]
            children = [convert(param) for param in node.attrs['params']]
            children.extend(convert(child) for child in node.children)
        elif kind == 'param':
            value = node.value
            type_code = TYPE_CODES[str(node.attrs['type'])]
        elif kind == 'bind':
            value = (node.value, bool(node.attrs.get('mutable')))
            if node.attrs.get('type') is not None:
                type_code = TYPE_CODES[str(node.attrs['type'])]
            children = [convert(child) for child in node.children]
        elif kind == 'return':
            children = [convert(child) for child in node.children]
        elif kind == 'literal':
            value = node.token.text
            if node.token.kind == 'id' and value in {'true', 'false'}:
                type_code = TYPE_CODES['bool']
        elif kind == 'name':
            value = node.value
        elif kind in {'prefix', 'binary'}:
            value = node.value
            children = [convert(child) for child in node.children]
        elif kind == 'call':
            children = [convert(child) for child in node.children]
        elif kind == 'program':
            children = [convert(child) for child in node.children]
        elif kind == 'assign':
            value = node.value
            children = [convert(child) for child in node.children]
        elif kind in {'if', 'while'}:
            children = [convert(node.children[0]), block(node.attrs['body'])]
            if node.attrs.get('else'):
                children.append(block(node.attrs['else']))
        elif kind == 'for':
            sequence = node.children[0]
            if sequence.kind != 'binary' or sequence.value != '..':
                raise AssertionError('Unexpected Python parser node in supported slice: for over ' + sequence.kind)
            value = (node.value, bool(node.attrs.get('mutable')))
            children = [convert(child) for child in sequence.children]
            children.append(block(node.attrs['body']))
        elif kind in {'break', 'continue'}:
            pass
        else:
            raise AssertionError('Unexpected Python parser node in supported slice: ' + kind)
        return (kind, token, value, type_code, tuple(children))

    # Blocks have no Python node; both trees key them without a token.
    def block(statements):
        return ('block', None, None, 0, tuple(convert(child) for child in statements))

    return convert(root), None


def _flat_tree(source, stdout):
    lines = stdout.decode('ascii').splitlines()
    header = lines[0].split()
    if header[0] == 'ERR':
        return None, tuple(header[1:])
    if header[0] != 'OK' or len(header) != 4:
        raise AssertionError('Unexpected parser worker output: ' + repr(stdout[:300]))
    root, node_count, edge_count = map(int, header[1:])
    nodes, edges = [], []
    for line in lines[1:]:
        parts = line.split()
        if parts[0] == 'N':
            if len(parts) != 8:
                raise AssertionError('Malformed N record: ' + line)
            _, kind, token_index, aux_index, value_code, type_code, first, count = parts
            nodes.append(tuple(map(int, (kind, token_index, aux_index, value_code,
                                         type_code, first, count))))
        elif parts[0] == 'E' and len(parts) == 2:
            edges.append(int(parts[1]))
        else:
            raise AssertionError('Malformed parser worker record: ' + line)
    if (len(nodes), len(edges)) != (node_count, edge_count):
        raise AssertionError('Parser worker node/edge counts disagree with header')
    tokens, _ = lex(source)
    if not 0 <= root < len(nodes):
        raise AssertionError('Parser worker root index is out of range')
    for kind, token_index, aux_index, value_code, type_code, first, count in nodes:
        if not (0 <= token_index < len(tokens) and 0 <= aux_index < len(tokens)):
            raise AssertionError('Parser worker token index is out of range')
        if not (0 <= first <= len(edges) and 0 <= count <= len(edges) - first):
            raise AssertionError('Parser worker child edge range is out of range')
    if any(not 0 <= child < len(nodes) for child in edges):
        raise AssertionError('Parser worker edge references an unknown node')

    def convert(index):
        kind_code, token_index, aux_index, value_code, type_code, first, count = nodes[index]
        kind = KIND_NAMES[kind_code]
        token = _token_key(tokens[token_index])
        value, children = None, []
        if kind == 'fn':
            value = (tokens[aux_index].text, value_code)
        elif kind in {'param', 'name'}:
            value = tokens[token_index].text
        elif kind == 'bind':
            value = (tokens[token_index].text, value_code == 1)
        elif kind == 'for':
            value = (tokens[aux_index].text, value_code == 1)
        elif kind == 'assign':
            value = tokens[token_index].text
        elif kind == 'block':
            token = None
        elif kind == 'literal':
            value = tokens[token_index].text
            if kind_code == 7:
                expected = 1 if value == 'true' else 0
                if value_code != expected:
                    raise AssertionError('Boolean literal value code disagrees with source spelling')
        elif kind in {'prefix', 'binary'}:
            value = tokens[token_index].text
        for child in edges[first:first + count]:
            children.append(convert(child))
        # 'else {}' is an empty else list in Python, so no else child.
        if kind == 'if' and len(children) == 3 and not children[2][4]:
            children.pop()
        return (kind, token, value, type_code, tuple(children))

    return convert(root), None


class SelfhostParserTests(unittest.TestCase):
    def parse_worker(self, source, timeout=20, backend='interpreter'):
        source_bytes = source if isinstance(source, bytes) else source.encode('ascii')
        return subprocess.run(
            [sys.executable, str(ROOT / 'uni.py'), 'run', str(DRIVER),
             '--backend', backend],
            input=source_bytes, capture_output=True, cwd=ROOT, timeout=timeout,
        )

    def assert_matches_frontend(self, source):
        expected, diagnostic = _python_tree(source)
        self.assertIsNone(diagnostic)
        run = self.parse_worker(source)
        self.assertEqual(run.returncode, 0, run.stderr.decode('utf-8', 'replace'))
        actual, error = _flat_tree(source, run.stdout)
        self.assertIsNone(error)
        self.assertEqual(actual, expected)

    def test_supported_scalar_functions_match_canonical_frontend_ast(self):
        for source in (
            FIXTURE.read_text(),
            'fn identity(x:i32)->i32 { return x }',
            'fn calculate(a:i32,b:i64)->i64 { let sum:i64 = a + b * 3 return sum }',
            'fn flags(x:bool)->bool { let y = !x return y }',
            'fn truth()->bool { return true } fn falsity()->bool { return false }',
            'fn numeric()->f64 { let ratio:f64 = 0.5 return ratio + 3e4 / 1.0 }',
            'fn operators(a:i32,b:i32)->bool { return a < b and b != 0 or a == 1 }',
            'fn types(a:i32,b:i64,c:u8,d:u32,e:u64,f:usize,g:f32,h:f64,i:bool,j:str)->void { return }',
            'fn precedence(x:i32)->i32 { return -x + 5 % 2 * 3 }',
            'fn invoke(x:i32)->i32 { return wrap(x + 1, 2) } fn wrap(a:i32,b:i32)->i32 {return a-b}',
            'fn empty()->void { return }',
            'fn empty_next()->void { return\n}',
        ):
            with self.subTest(source=source):
                self.assert_matches_frontend(source)

    def test_first_syntax_error_matches_frontend_token_span(self):
        for source in ('fn broken(x:i32 -> i32 { return x }',
                       'fn broken()->i32 { return (1 + ) }',
                       'fn broken()->i32 { return x } trailing',
                       'fn broken()->f64 { return 1e+ }',
                       'fn broken(x:i32 -> i32 { return 1e+ }'):
            with self.subTest(source=source):
                _, diagnostic = _python_tree(source)
                self.assertIsNotNone(diagnostic)
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr.decode('utf-8', 'replace'))
                tree, error = _flat_tree(source, run.stdout)
                self.assertIsNone(tree)
                code, token_index, start, end, line, col = error
                self.assertEqual(code, diagnostic.code)
                lossless, _ = lex(source)
                expected_token_index = next(
                    index for index, token in enumerate(lossless)
                    if (token.start, token.end) == (diagnostic.token.start, diagnostic.token.end)
                )
                self.assertEqual(int(token_index), expected_token_index)
                self.assertEqual((int(start), int(end), int(line), int(col)),
                                 (diagnostic.token.start, diagnostic.token.end,
                                  diagnostic.token.line, diagnostic.token.col))

    def test_unsupported_declarations_statements_and_owned_cleanup_are_explicit(self):
        cases = (
            ('type Pair {left:i32}', 'type'),
            ('fn branch(x:bool)->i32 { if x {return 1} return 0 }', 'if'),
            ('fn owner(x:Buffer(u8))->void { return }', 'Buffer'),
            ('fn mutable()->i32 { mut x:i32 = 1 return x }', 'mut'),
            ('fn needs()->void using IO { return }', 'using'),
            ('fn comptime_type(comptime T:Type)->void { return }', 'comptime'),
            ('fn array()->[4]i32 { return 0 }', '['),
            ('fn error()->!i32 { return 0 }', '!'),
            ('fn borrowed(x:ref i32)->void { return }', 'ref'),
            ('fn mutable(x:mut i32)->void { return }', 'mut'),
            ('fn call()->i32 { work() return 1 }', 'work'),
            ('fn call_then_let()->i32 { work() let value = 1 return value }', 'work'),
        )
        for source, unsupported in cases:
            with self.subTest(source=source):
                run = self.parse_worker(source)
                self.assertEqual(run.returncode, 0, run.stderr.decode('utf-8', 'replace'))
                _, error = _flat_tree(source, run.stdout)
                self.assertIsNotNone(error)
                self.assertEqual(error[0], 'E900')
                self.assertEqual((int(error[2]), int(error[3])),
                                 (source.rindex(unsupported), source.rindex(unsupported) + len(unsupported)))

    def test_recursion_depth_and_flat_node_edge_budgets_are_enforced(self):
        self.assert_matches_frontend('fn nested()->i32 { return ' + ('(' * 20) + '1' + (')' * 20) + ' }')
        deep = 'fn deep()->i32 { return ' + '(' * 66 + '1' + ')' * 66 + ' }'
        run = self.parse_worker(deep)
        self.assertEqual(run.returncode, 0, run.stderr.decode('utf-8', 'replace'))
        _, error = _flat_tree(deep, run.stdout)
        self.assertIsNotNone(error)
        self.assertEqual(error[0], 'E003')
        self.assertEqual((int(error[2]), int(error[3])),
                         (deep.index('(') + 40, deep.index('(') + 41))

        expression = '+'.join(['1'] * 32770)
        large = 'fn large()->i32 { return ' + expression + ' }'
        self.assertLess(len(large), 1024 * 1024)
        # The linear source stays below the parser's 1 MiB cap but its lexer
        # work exceeds the interpreter CLI's default step budget. Native here
        # exercises the same parser worker without that unrelated VM limit.
        run = self.parse_worker(large, timeout=25, backend='native')
        self.assertEqual(run.returncode, 0, run.stderr.decode('utf-8', 'replace'))
        _, error = _flat_tree(large, run.stdout)
        self.assertIsNotNone(error)
        self.assertEqual(error[0], 'E004')

    def test_non_ascii_input_reports_first_byte_span(self):
        source = b'fn bad()->i32 { return \xc3\xa9 }'
        run = self.parse_worker(source)
        self.assertEqual(run.returncode, 0, run.stderr.decode('utf-8', 'replace'))
        error = run.stdout.decode('ascii').splitlines()[0].split()
        self.assertEqual(error[:2], ['ERR', 'E001'])
        start, end, line, col = map(int, error[3:7])
        first = source.index(b'\xc3')
        self.assertEqual((start, end, line, col), (first, first + 1, 1, first + 1))
        malformed_then_non_ascii = b'fn bad()->i32 { return 1e+ \xc3 }'
        run = self.parse_worker(malformed_then_non_ascii)
        self.assertEqual(run.returncode, 0, run.stderr.decode('utf-8', 'replace'))
        later_error = run.stdout.decode('ascii').splitlines()[0].split()
        bad_byte = malformed_then_non_ascii.index(b'\xc3')
        self.assertEqual(later_error[:2], ['ERR', 'E001'])
        self.assertEqual(tuple(map(int, later_error[3:7])),
                         (bad_byte, bad_byte + 1, 1, bad_byte + 1))


if __name__ == '__main__':
    unittest.main()
