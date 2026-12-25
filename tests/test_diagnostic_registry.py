"""Every diagnostic code the compiler can emit must be in the registry.

The registry is section 3 of docs/design/design-order.md. A code is registered when
it has a row in a "Code | Meaning" table or falls in a range of the "Assigned"
column. The "Range" column is a reservation and registers nothing. The reverse
holds too: a registered code that nothing raises is in the "State | Codes" table.
"""
import io
from pathlib import Path
import re
import subprocess
import tokenize
import unittest

ROOT = Path(__file__).resolve().parent.parent
REGISTRY = ROOT / 'docs' / 'design/design-order.md'
CODE = re.compile(r'(?<![A-Za-z0-9_-])([EWRP])(\d{3})(?![0-9A-Za-z_])')
SPAN = re.compile(r'([EWRP])(\d{3})(?:-[EWRP]?(\d{3}))?')
# This program checks a small language that has error codes of its own.
OWN_LANGUAGE = 'applications/type_checker/'
TEXT_TOKENS = {tokenize.STRING, getattr(tokenize, 'FSTRING_MIDDLE', tokenize.STRING)}


def section(text):
    start = text.index('## 3. Diagnostic code registry')
    return text[start:text.index('\n## ', start + 1)]


def expand(cell):
    codes = set()
    for kind, first, last in SPAN.findall(cell):
        codes.update(f'{kind}{n:03d}' for n in range(int(first), int(last or first) + 1))
    return codes


def registered(text):
    """Codes with a row or an assigned range in the registry text."""
    codes, columns = set(), None
    for line in section(text).splitlines():
        if not line.startswith('|'):
            columns = None
            continue
        cells = [cell.strip() for cell in line.strip().strip('|').split('|')]
        if cells[0] in ('Range', 'Code') and len(cells) > 1:
            columns = cells
        elif columns and not set(cells[0]) <= set('- ') and len(cells) == len(columns):
            if columns[0] == 'Code':
                codes |= expand(cells[0])
            elif 'Assigned' in columns:
                codes |= expand(cells[columns.index('Assigned')])
    return codes


def used():
    """Map each code in a string of a non-test Python source to one file."""
    files = subprocess.run(['git', 'ls-files', '*.py'], cwd=ROOT, check=True,
                           capture_output=True, text=True).stdout.split()
    found = {}
    for name in files:
        if name.startswith(('tests/', OWN_LANGUAGE)):
            continue
        source = (ROOT / name).read_text()
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type in TEXT_TOKENS and 'noqa' not in token.line:
                for kind, number in CODE.findall(token.string):
                    found.setdefault(kind + number, name)
    return found


def unraised(text):
    """Map each code of the "State | Codes" table to retired or reserved."""
    states, inside = {}, False
    for line in section(text).splitlines():
        cells = [cell.strip() for cell in line.strip().strip('|').split('|')] if line.startswith('|') else ['']
        if cells[:2] == ['State', 'Codes']:
            inside = True
        elif not cells[0]:
            inside = False
        elif inside and cells[0] in ('retired', 'reserved'):
            states.update(dict.fromkeys(expand(cells[1]), cells[0]))
    return states


def raised():
    """Codes in a string of the compiler or of the self-hosted parser. Tools only name codes."""
    found = {code for code, name in used().items() if name == 'crank.py' or name.startswith('crank_lang/')}
    for path in (ROOT / 'selfhost').glob('*.crk'):
        for text in re.findall(r'"([^"\n]*)"', path.read_text()):
            found |= {kind + number for kind, number in CODE.findall(text)}
    return found


def missing(text, found):
    covered = registered(text)
    return {code: name for code, name in sorted(found.items()) if code not in covered}


class DiagnosticRegistryTests(unittest.TestCase):
    def test_every_emitted_code_is_registered(self):
        found = used()
        self.assertGreater(len(found), 100)
        absent = missing(REGISTRY.read_text(), found)
        self.assertEqual({}, absent, ''.join(
            f'\n{code} is used in {name} but has no row or assigned range in {REGISTRY.name} section 3'
            for code, name in absent.items()))

    def test_every_registered_code_is_raised_or_marked(self):
        text = REGISTRY.read_text()
        states = unraised(text)
        self.assertGreater(len(states), 40)
        found = raised()
        self.assertEqual([], sorted(registered(text) - found - set(states)),
                         'registered, but nothing raises these and no State row marks them')
        self.assertEqual([], sorted(set(states) & found), 'marked retired or reserved, but a source raises these')
        self.assertEqual([], sorted(set(states) - registered(text)), 'marked, but not registered')

    def test_removed_row_is_detected(self):
        text = REGISTRY.read_text()
        found = {'E191': 'frontend.py', 'E141': 'frontend.py', 'R005': 'runtime.py'}
        self.assertEqual({}, missing(text, found))
        row = re.search(r'^\| E191 \|.*\n', text, re.M).group(0)
        self.assertEqual({'E191': 'frontend.py'}, missing(text.replace(row, ''), found))
        assigned = re.search(r'^\| E140-E149.*\n', text, re.M).group(0)
        self.assertEqual({'E141': 'frontend.py'}, missing(text.replace(assigned, ''), found))

    def test_reserved_range_registers_nothing(self):
        text = REGISTRY.read_text()
        self.assertNotIn('E250', registered(text))
        self.assertNotIn('E270', registered(text))
        self.assertEqual({'E270': 'x.py'}, missing(text, {'E270': 'x.py'}))


if __name__ == '__main__':
    unittest.main()
