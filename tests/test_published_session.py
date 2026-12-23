"""Versioned immutable published state of the semantic session."""
from dataclasses import FrozenInstanceError
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

from crank_lang.incremental.semantic_session import _Published, _Staged

ROOT = Path(__file__).resolve().parents[1]


def indexes(state):
    return list(state.entries.items()), dict(state.invocations), dict(state.manifests)


class PublishedStateTests(unittest.TestCase):
    """The pure transitions, with strings standing in for snapshots and manifests."""

    def publish(self, state, *names, limit=2):
        for name in names:
            state = _Staged('key-' + name, name, 'snapshot-' + name, 'manifest-' + name).onto(state, limit)
        return state

    def test_state_and_its_indexes_reject_writes(self):
        state = self.publish(_Published(), 'a')
        with self.assertRaises(FrozenInstanceError):
            state.generation = 9
        for index in (state.entries, state.invocations, state.manifests):
            with self.assertRaises(TypeError):
                index['x'] = 1
            self.assertFalse(hasattr(index, 'clear') or hasattr(index, 'pop'))

    def test_each_transition_leaves_its_predecessor_unchanged(self):
        first = self.publish(_Published(), 'a', 'b')
        before = indexes(first)
        hit = _Staged('key-a', 'a').onto(first, 2)
        evicted = self.publish(hit, 'c')
        edited = _Staged('key-a2', 'a', 'snapshot-a2', 'manifest-a2').onto(first, 2)
        moved = _Staged('key-a', 'a', manifest='moved').onto(first, 2)
        self.assertEqual(indexes(first), before)
        self.assertEqual(indexes(first.emptied()), ([], {}, {}))
        self.assertEqual(list(hit.entries), ['key-b', 'key-a'])
        self.assertEqual((hit.generation, hit.hits), (first.generation, 1))
        # The hit protected a, so b goes, with every index entry it had.
        self.assertEqual(list(evicted.entries), ['key-a', 'key-c'])
        self.assertEqual(set(evicted.manifests), {'a', 'c'})
        self.assertEqual(set(evicted.invocations.values()), {'a', 'c'})
        # An edit supersedes its own revision and evicts no other entry.
        self.assertEqual(list(edited.entries), ['key-b', 'key-a2'])
        self.assertEqual(edited.manifests['a'], 'manifest-a2')
        # A moved collection root changes a manifest: that is content.
        self.assertEqual((moved.manifests['a'], moved.generation), ('moved', first.generation + 1))

    def test_generations_never_repeat_and_closing_is_final(self):
        states = [_Published()]
        states.append(self.publish(states[-1], 'a'))
        states.append(states[-1].emptied())
        states.append(self.publish(states[-1], 'a'))
        states.append(states[-1].emptied(closed=True))
        states.append(states[-1].emptied())
        self.assertEqual([state.generation for state in states], list(range(6)))
        self.assertEqual([state.closed for state in states], [False] * 4 + [True] * 2)


class VersionedSessionTests(unittest.TestCase):
    def client(self, body):
        with tempfile.TemporaryDirectory() as folder:
            script = Path(folder) / 'client.py'
            script.write_text(textwrap.dedent('''
                from pathlib import Path
                from unittest.mock import patch
                from crank_lang.incremental import semantic_session
                from crank_lang.incremental.semantic_session import SemanticSession, CompilerDrift, _Snapshot
                from tools.bench.benchmark_semantic_session import canonical_ir_sha256 as sha, compile_fresh
                root = Path(__file__).parent
                def write(name, value):
                    path = root / name
                    path.write_text('fn main()->i32{return ' + str(value) + '}')
                    return path
                def fails(kind, action):
                    try: action()
                    except kind: return
                    raise AssertionError('expected ' + kind.__name__)
                def consistent(session):
                    state = session._published
                    assert set(state.entries) == set(state.invocations)
                    assert set(state.manifests) == set(state.invocations.values())
                    assert all(state.manifests[name].key == key for key, name in state.invocations.items())
            ''') + textwrap.dedent(body))
            result = subprocess.run(
                [sys.executable, '-I', '-S', str(ROOT / 'crank_lang/incremental/semantic_session.py'), str(script)],
                capture_output=True, text=True, timeout=90)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_edits_move_the_generation_and_hits_and_failures_do_not(self):
        self.client('''
            from crank_lang.frontend.frontend import Fault
            session = SemanticSession(max_entries=2)
            entry, library = root / 'main.crk', root / 'lib.crk'
            entry.write_text('import lib.{value}\\nfn main()->i32{return value()}')
            seen = []
            for number in (1, 2, 1):
                library.write_text('pub fn value()->i32{return ' + str(number) + '}')
                miss = session.read(entry)
                hit = session.read(entry)
                assert sha(miss.result) == sha(hit.result) == sha(compile_fresh(entry))
                assert miss.key == hit.key and miss.generation == hit.generation == session.generation
                seen.append((miss.generation, miss.key))
                assert session.size == 1
                consistent(session)
            assert [generation for generation, _ in seen] == [1, 2, 3]
            assert seen[0][1] == seen[2][1] != seen[1][1]  # Same content again, but a later version.
            state = session._published
            library.write_text('pub fn value()->i32{return true}')
            for _ in range(2):
                fails(Fault, lambda: session.read(entry))
                assert session._published is state
            library.write_text('pub fn value()->i32{return 1}')
            assert session.read(entry).generation == 3
            assert (session.hits, session.misses) == (4, 3)
        ''')

    def test_callers_and_old_versions_are_isolated_from_the_published_snapshot(self):
        self.client('''
            import pickle
            def poison(ir):
                ir.functions['main'].attrs['poison'] = [1]
                ir.functions['main'].token.line = 999
                ir.functions['main'].children.clear()
                ir.program.children.clear()
                ir.functions.clear(); ir.source_inputs.clear(); ir.binding_info.clear()
            for fallback in (False, True):
                semantic_session._CREATED = False
                session = SemanticSession(max_entries=1)
                path = write('main.crk', 7)
                if fallback:
                    with patch('pickle.Pickler', side_effect=pickle.PicklingError('no')):
                        first = session.read(path).result
                else:
                    first = session.read(path).result
                expected = sha(first)
                old = session._published
                snapshot, = old.entries.values()
                assert (snapshot.data is None) == fallback
                for name in ('data', 'shared', 'tree'):
                    fails(AttributeError, lambda: setattr(snapshot, name, None))
                    fails(AttributeError, lambda: delattr(snapshot, name))
                poison(first)
                for _ in range(2):
                    again = session.read(path).result
                    assert sha(again) == expected
                    poison(again)
                write('main.crk', 8)
                edited = session.read(path).result
                assert sha(edited) != expected
                session.clear()
                # A version already read keeps its own answer through edit, eviction and clear.
                assert list(old.entries.values()) == [snapshot] and sha(snapshot.thaw()) == expected
                assert session.size == 0
                session.close()
        ''')

    def test_a_publication_that_fails_at_any_step_changes_nothing(self):
        self.client('''
            session = SemanticSession(max_entries=1)
            path = write('main.crk', 1)
            session.read(path)
            state, before = session._published, sha(session.read(path).result)
            state = session._published
            write('main.crk', 2)
            real = semantic_session.MappingProxyType
            for allowed in range(3):
                calls = []
                def limited(mapping):
                    calls.append(mapping)
                    if len(calls) > allowed: raise MemoryError('publication')
                    return real(mapping)
                with patch.object(semantic_session, 'MappingProxyType', limited):
                    fails(MemoryError, lambda: session.read(path))
                assert len(calls) == allowed + 1 and session._published is state
            with patch.object(semantic_session, 'replace', side_effect=MemoryError('state')):
                fails(MemoryError, lambda: session.read(path))
            assert session._published is state
            write('main.crk', 1)
            assert sha(session.read(path).result) == before
            assert (session.hits, session.misses, session.generation) == (2, 1, 1)
        ''')

    def test_requests_overtaken_by_a_clear_or_nested_request_do_not_publish(self):
        self.client('''
            session = SemanticSession(max_entries=2)
            a, b = write('a.crk', 1), write('b.crk', 2)
            def during(method, action, request):
                """Run action once inside request, where the snapshot is made or read."""
                original, pending = getattr(_Snapshot, method), [action]
                def wrapped(self, *args):
                    result = original(self, *args)
                    if pending: pending.pop()()
                    return result
                with patch.object(_Snapshot, method, wrapped):
                    return request()
            # Miss, cleared while running: answered and counted, not resurrected.
            read = during('__init__', session.clear, lambda: session.read(a))
            assert read.generation is None and sha(read.result) == sha(compile_fresh(a))
            assert (session.size, session.hits, session.misses) == (0, 0, 1)
            # Miss, overtaken by a nested miss: the nested publication stands.
            nested = []
            read = during('__init__', lambda: nested.append(session.read(b)), lambda: session.read(a))
            assert read.generation is None and nested[0].generation == session.generation
            assert set(session._entry_invocations.values()) == {str(b)} and session.misses == 3
            assert session.read(a).generation == session.generation and session.size == 2
            # A nested hit changes no content, so the outer hit still commits.
            generation, hits = session.generation, session.hits
            read = during('thaw', lambda: session.read(b), lambda: session.read(a))
            assert read.generation == session.generation == generation and session.hits == hits + 2
            assert list(session._entry_invocations[key] for key in session._entries) == [str(b), str(a)]
            # Hit, cleared while running: it names the version it was read from.
            read = during('thaw', session.clear, lambda: session.read(a))
            assert read.generation == generation != session.generation
            assert sha(read.result) == sha(compile_fresh(a)) and session.size == 0
            consistent(session)
            # Closed while running, before or after the last validation.
            session.read(a)
            publish = session._publish
            def late(base, staged):
                session.close()
                return publish(base, staged)
            with patch.object(session, '_publish', late):
                fails(CompilerDrift, lambda: session.read(a))
            assert session._closed and session.size == 0
            generation = session.generation
            session.clear()
            fails(CompilerDrift, lambda: session.read(a))
            assert session.generation > generation and session._closed
        ''')

    def test_eviction_keeps_every_index_of_a_version_in_step(self):
        self.client('''
            session = SemanticSession(max_entries=2)
            paths = [write(name + '.crk', number) for number, name in enumerate('abc')]
            session.read(paths[0]); session.read(paths[1])
            old = session._published
            session.read(paths[0])       # b is now the oldest.
            assert session.read(paths[2]).generation == 3
            assert set(session._manifests) == {str(paths[0]), str(paths[2])}
            assert set(old.manifests) == {str(paths[0]), str(paths[1])}
            consistent(session)
            write('a.crk', 5)            # An edit replaces a, and does not evict c.
            session.read(paths[0])
            assert set(session._manifests) == {str(paths[0]), str(paths[2])}
            hits = session.hits
            session.read(paths[2])
            assert session.hits == hits + 1 and session.size == 2
            session.read(paths[1])       # Evicted earlier: a miss that evicts a.
            assert set(session._manifests) == {str(paths[1]), str(paths[2])}
            consistent(session)
        ''')


if __name__ == '__main__':
    unittest.main()
