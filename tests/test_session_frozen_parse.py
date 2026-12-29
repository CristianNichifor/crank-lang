"""The session parse cache retains each tree as bytes, not as a second live graph.

A hit must still be the tree a fresh parse gives, private to its request, and
invalidation and diagnostics must stay those of a fresh compilation.
"""
import copy
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]

SOURCE = '''
type Pair(comptime T: Type) { left: T, right: T }
error Bad { Empty = "empty input" }

fn total(values: []i32) -> Bad!i32 {
    if values.len == 0 { fail Bad.Empty }
    mut sum: i32 = 0
    for value in values { sum += value }
    return sum
}

test "sum" {
    let pair = Pair(i32) { left: 1, right: 2 }
    assert_equal(pair.left + pair.right, 3)
}
'''

SCRIPT = '''
from pathlib import Path
import sys
sys.path.insert(0, ROOT)
from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.c.emitted_c import CEmissionSession
from crank_lang.frontend.frontend import Fault
from crank_lang.incremental.incremental_functions import _FrozenTree
from tools.bench.benchmark_semantic_session import (
    _emitted_bundle_sha256, canonical_ir_sha256, compile_fresh_stable)

work = Path(__file__).parent / 'work'
work.mkdir()
main, leaf = work / 'main.crk', work / 'leaf.crk'
LEAF = 'module work.leaf\\nexport fn score(x: i32) -> i32 {\\n    let y: i32 = x + 1\\n    return y\\n}\\n'
MAIN = 'module work.main\\nimport leaf.{score}\\n\\nfn main() {\\n    print(score(41))\\n}\\n'
leaf.write_text(LEAF)
main.write_text(MAIN)
session = CEmissionSession(reuse_unchanged_bundle=False)

def fresh():
    try:
        ir = compile_fresh_stable(main)
    except Fault as fault:
        return 'fault', fault.diagnostic.issue(), fault.diagnostic.token.file
    backend = CBackend(ir, profile='hosted')
    source, manifest = backend.generate()
    return 'ok', canonical_ir_sha256(ir), _emitted_bundle_sha256(
        source, manifest, backend.native_header, backend.native_modules, backend.native_entry)

def retained():
    try:
        e = session.compile(main, profile='hosted')
    except Fault as fault:
        return 'fault', fault.diagnostic.issue(), fault.diagnostic.token.file
    return 'ok', canonical_ir_sha256(e.ir), _emitted_bundle_sha256(
        e.source, e.manifest, e.native_header, e.native_modules, e.native_entry)

def request(expected, hits, misses):
    cache = session._functions._parse_cache
    before = cache.hits, cache.misses
    found, wanted = retained(), fresh()
    assert found == wanted, (found, wanted)
    assert found[0] == expected, found
    assert (cache.hits - before[0], cache.misses - before[1]) == (hits, misses), (cache.hits, cache.misses, before)
    assert cache._entries and all(type(tree) is _FrozenTree for tree in cache._entries.values())
    return found

cold = request('ok', 0, 2)
assert request('ok', 2, 0) == cold
# A body edit that does not type check: the diagnostic is the fresh one, at the fresh place.
leaf.write_text(LEAF.replace('x + 1', 'x + true'))
broken = request('fault', 1, 1)
assert broken[2] == str(leaf) and broken[1]['line'] == 3, broken
# The failed request is asked again: its parse is reused and it fails the same way.
assert request('fault', 2, 0) == broken
# An interface edit is reported in the importer, whose own tree was a parse hit.
leaf.write_text(LEAF.replace('x: i32', 'x: i32, extra: i32'))
caller = request('fault', 1, 1)
assert caller[2] == str(main) and caller != broken, caller
# The importer is repaired, then the original text returns: each state matches fresh.
main.write_text(MAIN.replace('score(41)', 'score(41, 1)'))
repaired = request('ok', 1, 1)
assert repaired != cold
leaf.write_text(LEAF)
main.write_text(MAIN)
assert request('ok', 0, 2) == cold
session.close()
print('ok')
'''


def _types(value, found):
    from crank_lang.frontend.frontend import Node, Ty
    if type(value) is Ty:
        found.append(value)
    elif type(value) is Node:
        _types([value.value, value.children, value.attrs], found)
    elif type(value) in (list, tuple):
        for item in value:
            _types(item, found)
    elif type(value) is dict:
        _types(list(value.values()), found)
    return found


class FrozenParseTreeTests(unittest.TestCase):
    def test_hit_is_the_fresh_tree_and_private_to_its_request(self):
        from crank_lang.frontend.modules import ParseCache, _parse_module
        from crank_lang.incremental.incremental_functions import _FrozenTree, _ProgramParseCache
        cache, plain = _ProgramParseCache(collect_identities=True), ParseCache(collect_identities=True)
        cache.begin_request()
        missed, identity = cache.parse_with_identity('m.crk', SOURCE)
        entry, = cache._entries.values()
        self.assertIs(type(entry), _FrozenTree)
        self.assertIs(type(entry.data), bytes)
        plain.parse_with_identity('m.crk', SOURCE)
        expected, expected_identity = plain.parse_with_identity('m.crk', SOURCE)
        self.assertEqual(missed, expected)
        first, first_identity = cache.parse_with_identity('m.crk', SOURCE)
        self.assertEqual((cache.hits, cache.misses), (1, 1))
        self.assertEqual(first, expected)
        self.assertEqual(first.dump(), _parse_module('m.crk', SOURCE).dump())
        self.assertEqual(first_identity, expected_identity)
        self.assertIs(first_identity, identity)
        # Immutable types are the same objects a deepcopy of the fresh tree keeps.
        self.assertEqual(len(_types(first, [])), len(_types(expected, [])))
        self.assertTrue(all(ty is kept for ty, kept in zip(_types(first, []), _types(copy.deepcopy(first), []))))
        # A request may rewrite its tree: the next hit is unaffected.
        first.children.clear()
        first.token.line = -1
        second = cache.parse('m.crk', SOURCE)
        self.assertIsNot(second, first)
        self.assertEqual(second, expected)
        self.assertIs(cache._entries[next(iter(cache._entries))], entry)

    def test_shared_immutable_records_keep_their_identity(self):
        from crank_lang.frontend.frontend import Node, StaticTable, Token, Ty
        from crank_lang.incremental.incremental_functions import _FrozenTree
        from crank_lang.semantics.affine import Affine
        ty, length = Ty('array', Ty('i32'), 4), Affine(2, (('n', 1),))
        table = StaticTable('t', Ty('i32'), (1, 2))
        token = Token('name', 'x', 0, 1, 1, 1, 'm.crk')
        leaf = Node('name', token, 'x', [], {'type': ty, 'length': length, 'table': table})
        tree = Node('block', token, None, [leaf, leaf], {'again': [leaf], 'types': (ty, ty)})
        frozen = _FrozenTree.freeze(tree)
        thawed, expected = copy.deepcopy(frozen), copy.deepcopy(tree)
        self.assertEqual(thawed, expected)
        self.assertIsNot(thawed, tree)
        self.assertIsNot(thawed.children[0], leaf)
        # Sharing inside the tree is kept as deepcopy keeps it.
        self.assertIs(thawed.children[0], thawed.children[1])
        self.assertIs(thawed.children[0], thawed.attrs['again'][0])
        self.assertIs(thawed.token, thawed.children[0].token)
        for name, value in (('type', ty), ('length', length), ('table', table)):
            self.assertIs(thawed.children[0].attrs[name], value)
            self.assertIs(expected.children[0].attrs[name], value)

    def test_tree_that_cannot_be_frozen_stays_a_private_live_copy(self):
        from crank_lang.frontend.frontend import Node
        from crank_lang.incremental import incremental_functions
        from crank_lang.incremental.incremental_functions import _FrozenTree, _ProgramParseCache
        self.assertIsNone(_FrozenTree.freeze(Node('x', None, lambda: None)))
        cache = _ProgramParseCache()
        with patch.object(incremental_functions.pickle, 'Pickler', side_effect=RecursionError):
            missed = cache.parse('m.crk', SOURCE)
        entry, = cache._entries.values()
        self.assertIs(type(entry), Node)
        self.assertIsNot(entry, missed)
        hit = cache.parse('m.crk', SOURCE)
        self.assertEqual((cache.hits, cache.misses), (1, 1))
        self.assertEqual(hit, missed)
        self.assertIsNot(hit, entry)
        # A changed text replaces the live entry by a frozen one.
        cache.parse('m.crk', SOURCE + '\n')
        entry, = cache._entries.values()
        self.assertIs(type(entry), _FrozenTree)

    def test_miss_freezes_the_parsed_tree_without_a_live_copy_or_a_load(self):
        from crank_lang.frontend.modules import _parse_module
        from crank_lang.incremental import incremental_functions
        from crank_lang.incremental.incremental_functions import _FrozenTree, _ProgramParseCache
        cache, calls = _ProgramParseCache(collect_identities=True), []
        copied, loaded = copy.deepcopy, incremental_functions._ThawTree.load

        def counted_copy(value, *rest):
            calls.append('copy')
            return copied(value, *rest)

        def counted_load(self):
            calls.append('load')
            return loaded(self)
        with patch.object(copy, 'deepcopy', counted_copy), \
                patch.object(incremental_functions._ThawTree, 'load', counted_load):
            missed, identity = cache.parse_with_identity('m.crk', SOURCE)
            self.assertEqual(calls, [])  # One write of the bytes, nothing else.
            entry, = cache._entries.values()
            self.assertIs(type(entry), _FrozenTree)
            # The caller rewrites the very tree the bytes were written from.
            missed.children[0].attrs['changed'] = True
            missed.children[0].token.text = 'changed'
            missed.children.reverse()
            missed.token.line = -1
            hit, hit_identity = cache.parse_with_identity('m.crk', SOURCE)
            self.assertEqual(calls, ['load'])
        self.assertEqual((cache.hits, cache.misses), (1, 1))
        fresh = _parse_module('m.crk', SOURCE, _identity_sink=lambda program, tokens: None)
        self.assertEqual(hit, fresh)
        self.assertEqual(hit.dump(), fresh.dump())
        self.assertNotEqual(missed, fresh)
        self.assertIs(hit_identity, identity)

    def test_bytes_of_a_parsed_tree_are_those_of_its_private_copy(self):
        from crank_lang.frontend.modules import _parse_module
        from crank_lang.incremental.incremental_functions import _FrozenTree
        sources = [('m.crk', SOURCE)] + [(str(path), path.read_text()) for path in (
            ROOT / 'core/text.crk', ROOT / 'core/sort.crk', ROOT / 'base/task.crk')]
        for lossless in ({}, {'_identity_sink': lambda program, tokens: None}):
            for path, text in sources:
                with self.subTest(path=path, lossless=bool(lossless)):
                    tree = _parse_module(path, text, **lossless)
                    direct, copied = _FrozenTree.freeze(tree), _FrozenTree.freeze(copy.deepcopy(tree))
                    self.assertEqual(direct.data, copied.data)
                    self.assertEqual(len(direct.shared), len(copied.shared))
                    self.assertTrue(all(a is b for a, b in zip(direct.shared, copied.shared)))
                    self.assertEqual(copy.deepcopy(direct), tree)

    def test_bytes_that_do_not_load_fall_back_to_a_fresh_parse_kept_live(self):
        import pickle
        from crank_lang.frontend.frontend import Node
        from crank_lang.frontend.modules import _parse_module
        from crank_lang.incremental import incremental_functions
        from crank_lang.incremental.incremental_functions import _FrozenTree, _ProgramParseCache
        fresh = _parse_module('m.crk', SOURCE, _identity_sink=lambda program, tokens: None)
        for failure in (pickle.UnpicklingError('bad'), RecursionError(), AttributeError('gone'), EOFError()):
            with self.subTest(failure=type(failure).__name__):
                cache = _ProgramParseCache(collect_identities=True)
                cache.parse_with_identity('other.crk', SOURCE)
                _, identity = cache.parse_with_identity('m.crk', SOURCE)
                with patch.object(incremental_functions._ThawTree, 'load', side_effect=failure):
                    found, found_identity = cache.parse_with_identity('m.crk', SOURCE)
                self.assertEqual((cache.hits, cache.misses), (0, 3))
                self.assertEqual(found, fresh)
                self.assertEqual(found_identity, identity)
                kept = cache._entries[cache._by_path['m.crk']]
                self.assertIs(type(kept), Node)
                self.assertIsNot(kept, found)
                self.assertIsNone(cache._keep_live)
                # Only that revision stays live; it is reused privately from now on.
                self.assertIs(type(cache._entries[cache._by_path['other.crk']]), _FrozenTree)
                found.children.clear()
                again, again_identity = cache.parse_with_identity('m.crk', SOURCE)
                self.assertEqual((cache.hits, cache.misses), (1, 3))
                self.assertEqual(again, fresh)
                self.assertIsNot(again, kept)
                self.assertIs(again_identity, found_identity)
                self.assertEqual(cache.parse('other.crk', SOURCE), _parse_module(
                    'other.crk', SOURCE, _identity_sink=lambda program, tokens: None))
                cache.parse('m.crk', SOURCE + '\n')
                self.assertIs(type(cache._entries[cache._by_path['m.crk']]), _FrozenTree)
                self.assertEqual(len(cache._entries), 2)

    def test_documented_hits_keep_private_current_metadata(self):
        from crank_lang.frontend.modules import ModuleLoader
        from crank_lang.incremental.incremental_functions import _FrozenTree, _ProgramParseCache
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp).resolve() / 'main.crk'
            path.write_text('/// First words.\nfn main() {}\n')
            cache = _ProgramParseCache(collect_identities=True)

            def loaded():
                cache.begin_request()
                loader = ModuleLoader(parse_cache=cache, stable_identities=True, item_docs=True)
                tree, _, diagnostics, _ = loader.load(path)
                self.assertEqual(diagnostics, [])
                self.assertTrue(all(type(held) is _FrozenTree for held in cache._entries.values()))
                return tree, loader.item_docs
            tree, first = loaded()
            self.assertEqual(first['comments'][0].text, '/// First words.')
            self.assertEqual(first['comments'][0].file, str(path))
            first['comments'][0].text = 'corrupted'
            first['declarations'].clear()
            tree.children.clear()
            hits, misses = cache.hits, cache.misses
            tree, unchanged = loaded()
            self.assertEqual((cache.hits - hits, cache.misses - misses), (1, 0))
            self.assertEqual(unchanged['comments'][0].text, '/// First words.')
            self.assertTrue(unchanged['declarations'] and tree.children)
            path.write_text('\n/// Other words.\nfn main() {}\n')
            hits, misses = cache.hits, cache.misses
            tree, updated = loaded()
            self.assertEqual((cache.hits - hits, cache.misses - misses), (0, 1))
            self.assertEqual(updated['comments'][0].text, '/// Other words.')
            self.assertEqual(updated['comments'][0].line, 2)
            self.assertEqual(next(node for node in tree.children if node.kind == 'fn').token.line, 3)
            self.assertEqual(len(cache._entries), 1)

    def test_invalidation_and_diagnostics_match_fresh_compilation(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / 'client.py'
            script.write_text(textwrap.dedent(SCRIPT).replace('ROOT', repr(str(ROOT))))
            done = subprocess.run(
                [sys.executable, '-I', '-S', str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'), str(script)],
                capture_output=True, text=True, timeout=600)
            self.assertEqual(done.returncode, 0, done.stderr[-4000:])
            self.assertEqual(done.stdout.strip(), 'ok')


if __name__ == '__main__':
    unittest.main()
