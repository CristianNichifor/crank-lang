"""The session parse cache writes each plain record of a miss with less work.

The bytes must stay exactly those of the plain spelling of the rule: a Token or
Node with its declared attribute layout is its class and field values, anything
else its named state. A request that changes a private declaration misses only
that file, reloads the others, and matches a compilation without the cache.
"""
import copy
import io
from pathlib import Path
import pickle
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]

MAIN = 'import helper.{twice}\n\nfn main() {\n    let doubled: i32 = twice(21)\n    print(doubled)\n}\n'
HELPER = '''fn scale(n: i32) -> i32 { return 2 * n }

pub fn twice(n: i32) -> i32 { return scale(n) }
'''
# Each edit touches only declarations main.crk cannot name.
PRIVATE_EDITS = (
    ('body', HELPER.replace('return 2 * n', 'return n + n')),
    ('signature', HELPER.replace('scale(n: i32)', 'scale(n: i32, by: i32)').replace('2 * n', 'by * n')
     .replace('scale(n)', 'scale(n, 2)')),
    ('rename', HELPER.replace('scale', 'stretch')),
    ('added', HELPER.replace('2 * n', 'factor() * n') + '\nfn factor() -> i32 { return 2 }\n'),
    ('type', 'type Factor { by: i32 }\n\n' + HELPER.replace('return 2 * n', 'let f = Factor { by: 2 }\n    return f.by * n')),
)
BROKEN_PRIVATE = HELPER.replace('fn scale(n: i32) -> i32 { return 2 * n }\n', '')


SESSION_SCRIPT = '''
from pathlib import Path
import sys
sys.path.insert(0, ROOT)
from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.c.emitted_c import CEmissionSession
from crank_lang.incremental.incremental_functions import _FrozenTree
from tools.bench.benchmark_semantic_session import (
    _emitted_bundle_sha256, canonical_ir_sha256, compile_fresh_stable)

work = Path(__file__).parent / 'work'
work.mkdir()
main, helper = work / 'main.crk', work / 'helper.crk'
main.write_text(MAIN_TEXT)
session = CEmissionSession(reuse_unchanged_bundle=False)
cache = session._functions._parse_cache

def fresh():
    ir = compile_fresh_stable(main)
    backend = CBackend(ir, profile='hosted')
    source, manifest = backend.generate()
    return canonical_ir_sha256(ir), _emitted_bundle_sha256(
        source, manifest, backend.native_header, backend.native_modules, backend.native_entry)

def request(text, hits, misses):
    helper.write_text(text)
    before = cache.hits, cache.misses
    e = session.compile(main, profile='hosted')
    found = canonical_ir_sha256(e.ir), _emitted_bundle_sha256(
        e.source, e.manifest, e.native_header, e.native_modules, e.native_entry)
    wanted = fresh()
    assert found == wanted, (found, wanted)
    assert session._functions._parse_cache is cache
    assert (cache.hits - before[0], cache.misses - before[1]) == (hits, misses), (cache.hits, cache.misses, before)
    assert len(cache._entries) == 2 and all(type(tree) is _FrozenTree for tree in cache._entries.values())
    return found

cold = request(HELPER_TEXT, 0, 2)
assert request(HELPER_TEXT, 2, 0) == cold
seen = {cold}
for name, text in EDITS:
    # Only helper.crk misses; main.crk, which cannot name what changed, is reloaded.
    changed = request(text, 1, 1)
    assert request(text, 2, 0) == changed, name
    seen.add(changed)
assert len(seen) > 2, seen
assert request(HELPER_TEXT, 1, 1) == cold
session.close()
print('ok')
'''


def _reference_freeze(tree):
    """The rule spelled plainly: what the bytes of a tree are defined to be."""
    from crank_lang.frontend.frontend import Node, StaticTable, Token, Ty
    from crank_lang.incremental.incremental_functions import _ProgramParseCache, _shared_record
    from crank_lang.semantics.affine import Affine
    shared = []

    def position(value):
        shared.append(value)
        return _shared_record, (len(shared) - 1,)

    def record(names):
        def reduce(value):
            state = vars(value)
            if tuple(state) == names:
                return type(value), tuple(state.values())
            return value.__reduce_ex__(pickle.HIGHEST_PROTOCOL)
        return reduce
    table = {Ty: position, Affine: position, StaticTable: position}
    for plain in (Token, Node):
        table[plain] = record(_ProgramParseCache._positional(plain))
    stream = io.BytesIO()
    pickler = pickle.Pickler(stream, protocol=pickle.HIGHEST_PROTOCOL)
    pickler.dispatch_table = table
    pickler.dump(tree)
    return stream.getvalue(), shared


def _parsed(path, text, lossless=True):
    from crank_lang.frontend.modules import _parse_module
    options = {'_identity_sink': lambda program, tokens: None} if lossless else {}
    return _parse_module(path, text, **options)


class RecordWriterTests(unittest.TestCase):
    def assert_reference_bytes(self, tree):
        from crank_lang.incremental.incremental_functions import _ProgramParseCache
        frozen, (data, shared) = _ProgramParseCache._freeze(tree), _reference_freeze(tree)
        self.assertEqual(frozen.data, data)
        self.assertEqual(len(frozen.shared), len(shared))
        self.assertTrue(all(a is b for a, b in zip(frozen.shared, shared)))
        return frozen

    def test_parsed_sources_keep_the_reference_bytes(self):
        sources = [('main.crk', MAIN), ('helper.crk', HELPER)] + [(name, text) for name, text in PRIVATE_EDITS]
        sources += [(str(path), path.read_text()) for path in (
            ROOT / 'core/text.crk', ROOT / 'core/sort.crk', ROOT / 'base/task.crk')]
        for lossless in (False, True):
            for path, text in sources:
                with self.subTest(path=path, lossless=lossless):
                    tree = _parsed(path, text, lossless)
                    before = copy.deepcopy(tree)
                    frozen = self.assert_reference_bytes(tree)
                    # Writing reads the tree: no record gained, lost or reordered an attribute.
                    self.assertEqual(tree, before)
                    self.assertEqual(_reference_freeze(tree)[0], _reference_freeze(before)[0])
                    self.assertEqual(copy.deepcopy(frozen), tree)

    def test_other_layouts_and_subclasses_keep_the_reference_bytes(self):
        from dataclasses import dataclass
        from crank_lang.frontend.frontend import Node, Token, Ty

        @dataclass
        class Marked(Token):
            pass
        Marked.__qualname__, Marked.__module__ = 'Marked', __name__
        globals()['Marked'] = Marked
        self.addCleanup(globals().pop, 'Marked')

        plain = Token('name', 'x', 0, 1, 1, 1, 'm.crk')
        extra = Token('name', 'y', 2, 3, 1, 3, 'm.crk')
        extra.note = ['kept']
        reordered = Token('name', 'z', 4, 5, 1, 5, 'm.crk')
        del reordered.kind
        reordered.kind = 'name'
        missing = Token('name', 'w', 6, 7, 1, 7, 'm.crk')
        del missing.file
        derived = Marked('name', 'v', 8, 9, 1, 9, 'm.crk')
        late = Node('name', plain, 'x')
        late.resolved = extra
        swapped = Node('name', reordered, 'z')
        swapped.attrs = swapped.__dict__.pop('attrs')  # Same names and order: still positional.
        moved = Node('name', missing, 'w')
        moved.kind = moved.__dict__.pop('kind')
        tree = Node('block', plain, None, [late, swapped, moved, Node('name', derived, 'v', [], {'type': Ty('i32')})])
        frozen = self.assert_reference_bytes(tree)
        loaded = copy.deepcopy(frozen)
        self.assertEqual([list(vars(node)) for node in loaded.children],
                         [list(vars(node)) for node in tree.children])
        self.assertEqual([list(vars(node.token)) for node in loaded.children],
                         [list(vars(node.token)) for node in tree.children])
        self.assertIs(loaded.token, loaded.children[0].token)
        self.assertEqual(loaded.children[0].resolved.note, ['kept'])
        self.assertIsNot(loaded.children[0].resolved.note, extra.note)
        self.assertIs(type(loaded.children[3].token), Marked)
        self.assertIs(loaded.children[3].attrs['type'], tree.children[3].attrs['type'])


def _outcome(path, parse_cache):
    from crank_lang.frontend.frontend import Fault
    from crank_lang.frontend.modules import ModuleLoader
    loader = ModuleLoader(parse_cache=parse_cache, stable_identities=True)
    try:
        program, _, diagnostics, _ = loader.load(path)
    except Fault as fault:
        program, diagnostics = None, [fault.diagnostic]
    return (None if program is None else program.dump(),
            [(found.issue(), found.token.file, found.token.line, found.token.col, found.token.text)
             for found in diagnostics])


class ChangedPrivateDeclarationTests(unittest.TestCase):
    def test_a_private_edit_misses_one_file_and_matches_loads_without_the_session_cache(self):
        from crank_lang.frontend.modules import ParseCache
        from crank_lang.incremental.incremental_functions import _FrozenTree, _ProgramParseCache
        with tempfile.TemporaryDirectory() as tmp:
            main, helper = Path(tmp).resolve() / 'main.crk', Path(tmp).resolve() / 'helper.crk'
            main.write_text(MAIN)
            cache = _ProgramParseCache(collect_identities=True)
            steps = [('clean', HELPER, (0, 2), False), ('unchanged', HELPER, (2, 0), False)]
            for name, text in PRIVATE_EDITS:
                steps += [(name, text, (1, 1), False), (name + ' again', text, (2, 0), False)]
            steps += [('missing private', BROKEN_PRIVATE, (1, 1), True), ('reverted', HELPER, (1, 1), False)]
            for name, text, counts, fails in steps:
                with self.subTest(step=name):
                    helper.write_text(text)
                    hits, misses = cache.hits, cache.misses
                    cache.begin_request()
                    found = _outcome(main, cache)
                    self.assertEqual((cache.hits - hits, cache.misses - misses), counts)
                    self.assertEqual(found, _outcome(main, ParseCache(collect_identities=True)))
                    self.assertEqual(found, _outcome(main, None))
                    self.assertEqual(bool(found[1]), fails)
                    # One retained revision per path, each the bytes of its current text.
                    self.assertEqual(set(cache._by_path), {str(main), str(helper)})
                    for path, source in ((main, MAIN), (helper, text)):
                        held = cache._entries[cache._by_path[str(path)]]
                        self.assertIs(type(held), _FrozenTree)
                        self.assertEqual(held.data, _reference_freeze(_parsed(str(path), source))[0])

    def test_trees_of_a_request_that_misses_one_file_stay_private(self):
        from crank_lang.incremental.incremental_functions import _ProgramParseCache
        cache = _ProgramParseCache(collect_identities=True)
        edited = PRIVATE_EDITS[1][1]

        def request(helper_text):
            cache.begin_request()
            return cache.parse('main.crk', MAIN), cache.parse('helper.crk', helper_text)

        def spoil(tree):
            for node in tree.children:
                node.token.text, node.token.line = 'spoiled', -1
                node.attrs['spoiled'] = tree
                node.children.clear()
            tree.children.reverse()
        first = request(HELPER)
        for tree in first:
            spoil(tree)
        # main.crk reloads next to a missed helper.crk; both requests then rewrite their trees.
        second = request(edited)
        self.assertEqual((cache.hits, cache.misses), (1, 3))
        self.assertEqual(second, (_parsed('main.crk', MAIN), _parsed('helper.crk', edited)))
        for tree in second:
            spoil(tree)
        third, fourth = request(edited), request(edited)
        self.assertEqual((cache.hits, cache.misses), (5, 3))
        self.assertEqual(third, (_parsed('main.crk', MAIN), _parsed('helper.crk', edited)))
        self.assertEqual(fourth, third)
        for left, right in zip(third, fourth):
            self.assertIsNot(left, right)
            for a, b in zip(left.children, right.children):
                self.assertIsNot(a, b)
                self.assertIsNot(a.token, b.token)
                self.assertIsNot(a.children, b.children)
                self.assertIsNot(a.attrs, b.attrs)

    def test_emitted_c_after_private_edits_is_that_of_a_fresh_compilation(self):
        # The session needs the strict bootstrap, so it runs in its own interpreter.
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp).resolve() / 'drive.py'
            script.write_text(textwrap.dedent(SESSION_SCRIPT).replace('ROOT', repr(str(ROOT)))
                              .replace('MAIN_TEXT', repr(MAIN)).replace('HELPER_TEXT', repr(HELPER))
                              .replace('EDITS', repr(PRIVATE_EDITS)))
            done = subprocess.run(
                [sys.executable, '-I', '-S', str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'), str(script)],
                capture_output=True, text=True, timeout=600)
            self.assertEqual(done.returncode, 0, done.stderr[-4000:])
            self.assertEqual(done.stdout.strip(), 'ok')


if __name__ == '__main__':
    unittest.main()
