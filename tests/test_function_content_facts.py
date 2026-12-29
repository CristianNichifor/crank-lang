"""Facts a session keeps by the content of a function: when they serve, and when they must not."""
import copy
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.emitted_c import _EmissionTransaction
from crank_lang.backends.c.emission_fragments import _FunctionContents
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower

ROOT = Path(__file__).resolve().parents[1]

SESSION = '''
from pathlib import Path
root = Path(__file__).parent
from crank_lang.backends.c.backend import CBackend, _Survey
from crank_lang.backends.c.emitted_c import CEmissionSession
from crank_lang.backends.c.emission_fragments import _FunctionContents
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.ir.ir import lower

path = root / 'main.crk'
source = ('import "base:mem"\\n'
          'fn one(n: i32) -> i32 { return n + 1 }\\n'
          'fn two(n: i32) -> i32 { return one(n) + 2 }\\n'
          'fn heap(n: i32) -> i32 { return n * 2 }\\n'
          'fn main() { print(two(1) + heap(2)) }\\n')
served, walked = [], []
kept, keep = _FunctionContents.kept, _FunctionContents.keep

def watch_kept(self, question, function, names=None):
    fact = kept(self, question, function, names)
    if fact is not None: served.append((question, function.value))
    return fact

def watch_keep(self, question, function, fact, names=None):
    walked.append((question, function.value))
    keep(self, question, function, fact, names)

_FunctionContents.kept, _FunctionContents.keep = watch_kept, watch_keep
session = CEmissionSession()

def fresh():
    _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(path)
    assert not diagnostics, diagnostics
    backend = CBackend(lower(checker, stable_bindings=True))
    source, manifest = backend.generate()
    return source, manifest, backend.native_header, dict(backend.native_modules), backend.native_entry

def request(source):
    served.clear(); walked.clear()
    path.write_text(source)
    item = session.emit(path)
    result = item.source, item.manifest, item.native_header, dict(item.native_modules), item.native_entry
    assert result == fresh(), source
    return result

def asked(events, question):
    return {name.split('__')[-1] for kind, name in events if kind == question}

request(source)
assert not served and {'one', 'two', 'heap', 'main'} <= asked(walked, 'survey') & asked(walked, 'linkage'), walked
# Only the edited function is walked again.
source = source.replace('n + 1', 'n + 3')
request(source)
assert asked(walked, 'survey') == asked(walked, 'linkage') == {'one'}, walked
# Moving the text changes no fact.
source = '// moved\\n' + source
request(source)
assert not walked, walked
# A body that starts to use the heap, and stops again, changes what the program needs.
without = request(source)
grown = source.replace('return n * 2', 'mut memory = system_allocator() mut data = try buffer(i32, mut memory, 3) data[0] = n return data[0]')
grown = grown.replace('fn heap(n: i32) -> i32', 'fn heap(n: i32) -> mem.Error!i32').replace('heap(2)', '(heap(2) catch 0)')
assert request(grown) != without and asked(walked, 'survey') == {'heap', 'main'}, walked
assert request(source) == without and asked(walked, 'survey') == {'heap', 'main'}, walked
# A new function changes what a name can mean: linkage is walked again, the survey is not.
source += 'fn three(n: i32) -> i32 { return two(n) }\\n'
source = source.replace('print(two(1)', 'print(three(1)')
request(source)
assert asked(walked, 'survey') == {'main', 'three'}, walked
assert {'one', 'two', 'heap', 'main', 'three'} <= asked(walked, 'linkage'), walked

# Control: a wrong fact reaches the backend, so the comparison with a fresh compile would see a stale one.
session._facts = {key: ((False, False, False, True, False) if key[0] == 'survey' else fact) if type(key) is tuple else fact
                  for key, fact in session._facts.items()}
assert 'survey' not in session._facts
seen = []
add = _Survey.add
def watch_add(self, functions):
    add(self, functions)
    if self.contents is not None: seen.extend(row[4] for row in self.functions.values())
_Survey.add = watch_add
path.write_text(source.replace('n + 3', 'n + 4'))
session.emit(path)
assert any(seen), 'a kept fact was not used'
session.close()
'''


class FunctionContentFacts(unittest.TestCase):
    def functions(self, source):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'main.crk'
            path.write_text(source)
            _, checker, diagnostics, _ = compile_path(path)
        self.assertEqual(diagnostics, [])
        return lower(checker)

    def test_requests_walk_only_changed_functions_and_match_a_fresh_compile(self):
        with tempfile.TemporaryDirectory() as folder:
            client = Path(folder) / 'client.py'
            client.write_text(SESSION)
            done = subprocess.run([sys.executable, '-I', '-S', ROOT / 'crank_lang/incremental/compiler_bootstrap.py', client],
                                  capture_output=True, text=True, timeout=120)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_a_fact_serves_equal_content_and_equal_names_only(self):
        source = 'fn one(n: i32) -> i32 { return n + 1 }\nfn main() { print(one(1)) }\n'
        ir = self.functions(source)
        one = next(fn for fn in ir.functions.values() if fn.value.endswith('one'))
        names = {'one', 'main'}
        first = _FunctionContents(None)
        first.keep('survey', one, ('plain',))
        first.keep('linkage', one, ('named',), names)
        def ask(function, names=names, facts=first.staged):
            later = _FunctionContents(facts)
            return later.kept('survey', function), later.kept('linkage', function, names)
        self.assertEqual(ask(copy.deepcopy(one)), (('plain',), ('named',)))
        self.assertEqual(ask(one, {'one', 'main', 'new'}), (('plain',), None))
        self.assertEqual(ask(one, {'main'}), (('plain',), None))
        changed = copy.deepcopy(one)
        changed.children[0].kind = 'changed'
        self.assertEqual(ask(changed), (None, None))
        changed = copy.deepcopy(one)
        changed.attrs['loop'] = True
        self.assertEqual(ask(changed), (None, None))
        # Control: were the digest blind to the change, the old fact would serve.
        blind = _FunctionContents(first.staged)
        blind.digests[id(changed)] = changed, first.digest(one)
        self.assertEqual(blind.kept('survey', changed), ('plain',))

    def test_facts_no_request_asked_for_again_are_dropped(self):
        ir = self.functions('fn one(n: i32) -> i32 { return n + 1 }\nfn main() { print(one(1)) }\n')
        one, main = (next(fn for fn in ir.functions.values() if fn.value.endswith(name)) for name in ('one', 'main'))
        first = _FunctionContents(None)
        first.keep('survey', one, ('one',))
        first.keep('survey', main, ('main',))
        second = _FunctionContents(first.staged)
        second.kept('survey', main)
        self.assertEqual(list(second.staged.values()), [('main',)])

    def test_a_program_whose_text_no_digest_keys_is_walked_as_before(self):
        ir = self.functions('fn one(n: i32) -> i32 { return n + 1 }\nfn main() { print(one(1)) }\n')
        transaction = _EmissionTransaction({}, {}, None)
        self.assertIs(transaction.contents_for(ir), transaction.contents)
        exported = self.functions('export extern "C" fn one(n: i32) -> i32 { return n + 1 }\nfn main() { print(one(1)) }\n')
        self.assertTrue(exported.exports)
        self.assertIsNone(transaction.contents_for(exported))


if __name__ == '__main__':
    unittest.main()
