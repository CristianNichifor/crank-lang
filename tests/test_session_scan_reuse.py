"""A session scans a C text for names once while the program's names stay the same."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.backend import referenced_names
from crank_lang.backends.c.emitted_c import _EmissionTransaction

ROOT = Path(__file__).resolve().parents[1]

SESSION = '''
from pathlib import Path
from unittest import mock
root = Path(__file__).parent
from crank_lang.backends.c import backend as c_backend
from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.c.emitted_c import CEmissionSession
from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.ir.ir import lower

LEFT = 'module app.left\\nfn own(n: i32) -> i32 { return n * 3 }\\nexport fn left(n: i32) -> i32 { return %s }\\n'
RIGHT = 'module app.right\\nimport left.{left}\\nexport fn right(n: i32) -> i32 { return left(n) + 1 }\\n'
MAIN = 'module app.main\\nimport left.{left}\\nimport right.{right}\\nfn main() { print(left(1) + right(2)) }\\n'
app = root / 'app'
app.mkdir()
(app / 'main.crk').write_text(MAIN)
(app / 'right.crk').write_text(RIGHT)

def bundle(item):
    return item.source, item.manifest, item.native_header, dict(item.native_modules), item.native_entry

def fresh():
    _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(app / 'main.crk')
    assert not diagnostics, diagnostics
    backend = CBackend(lower(checker, stable_bindings=True))
    source, manifest = backend.generate()
    return source, manifest, backend.native_header, dict(backend.native_modules), backend.native_entry

session = CEmissionSession()

def request(left):
    (app / 'left.crk').write_text(left)
    with mock.patch.object(c_backend, 'referenced_names', wraps=c_backend.referenced_names) as scan:
        emission = session.emit(app / 'main.crk')
    return bundle(emission), scan.call_count

result, cold = request(LEFT % 'own(n) + 1')
assert result == fresh() and cold > 5, cold
# A private edit writes few new texts; the others keep their answer.
result, private = request(LEFT % 'own(n) + 2')
assert result == fresh() and 0 < private < cold / 2, (private, cold)
# A private edit can also drop the only call of a function.
result, _ = request(LEFT % 'n + 2')
assert result == fresh()
# A new function changes the names, so every text is scanned again.
helper = LEFT % 'own(n) + added(n)' + 'fn added(n: i32) -> i32 { return n }\\n'
result, named = request(helper)
assert result == fresh() and named >= cold, (named, cold)

# A request that fails publishes nothing, and the next one still reuses.
held = session._references
try: request(helper.replace('return n }', 'return missing }'))
except Fault: pass
else: raise AssertionError('the invalid edit was accepted')
assert held is not None and held is session._references
result, recovered = request(helper.replace('return n }', 'return n + 4 }'))
assert result == fresh() and recovered < cold / 2, (recovered, cold)

# Control: answers that are wrong for the texts do reach the output, so the comparisons above see a stale one.
names, found = session._references
session._references = names, {text: frozenset() for text in found}
try: result, _ = request(helper.replace('return n }', 'return n + 5 }'))
except Exception: result = None
assert result != fresh()

session.clear()
assert session._references is None
result, cleared = request(helper)
assert result == fresh() and cleared >= cold, (cleared, cold)
session.close()
assert session._references is None
'''


class SessionScanReuse(unittest.TestCase):
    def test_requests_reuse_scans_and_match_a_fresh_compile(self):
        with tempfile.TemporaryDirectory() as folder:
            client = Path(folder) / 'client.py'
            client.write_text(SESSION)
            done = subprocess.run([sys.executable, '-I', '-S', ROOT / 'crank_lang/incremental/compiler_bootstrap.py', client],
                                  capture_output=True, text=True, timeout=120)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def answers(self, previous, named, text):
        scanned = []
        def scan(value):
            scanned.append(value)
            return referenced_names(value, named)
        transaction = _EmissionTransaction({}, {}, None, previous)
        ask = transaction.references(named, scan)
        answer = ask(text)
        self.assertIs(ask(text), answer)  # once in a request, whatever the last one knew
        return answer, len(scanned), transaction.staged_references

    def test_changed_names_drop_every_answer(self):
        text = 'return u_one(u_two(1));'
        one, two = {'u_one': 'one'}, {'u_one': 'one', 'u_two': 'two'}
        first, scans, held = self.answers(None, one, text)
        self.assertEqual((first, scans), ({'one'}, 1))
        self.assertEqual(self.answers(held, dict(one), text)[:2], ({'one'}, 0))
        self.assertEqual(self.answers(held, two, text)[:2], ({'one', 'two'}, 1))
        # The same C name for another function is another answer too.
        self.assertEqual(self.answers(held, {'u_one': 'other'}, text)[:2], ({'other'}, 1))

        # Control: without the comparison of the names the answer is stale.
        class Same(dict):
            def __eq__(self, other): return True
            __hash__ = None
        self.assertEqual(self.answers((Same(one), held[1]), two, text)[:2], ({'one'}, 0))

    def test_only_the_texts_of_this_request_are_kept(self):
        named = {'u_one': 'one'}
        _, _, held = self.answers(None, named, 'u_one();')
        _, _, held = self.answers(held, named, 'u_one(2);')
        self.assertEqual(set(held[1]), {'u_one(2);'})


if __name__ == '__main__':
    unittest.main()
