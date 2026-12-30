"""The key of a published manifest is recorded once and reused by verified reuse."""
import collections
from types import MappingProxyType, SimpleNamespace
import unittest

from crank_lang.incremental.semantic_session import (
    SemanticSession, SessionRead, _Published, _Staged)


class _Manifest:
    """A manifest whose key costs a count each time it is derived."""

    def __init__(self, value, collections=()):
        self.value = value
        self.collections = collections
        self.derived = 0

    def __eq__(self, other):
        return type(other) is _Manifest and other.value == self.value

    __hash__ = None

    @property
    def key(self):
        self.derived += 1
        return 'key-' + self.value


class _Stored:
    def __init__(self, result):
        self.result = result

    def thaw_at(self, roots):
        return (self.result, roots)


def _session(state, holds):
    """The parts of a session that verified reuse and publication touch."""
    answers = iter(holds)
    checked = []

    def manifest_still_holds(manifest, resolved):
        checked.append((manifest, resolved))
        return next(answers)

    session = SimpleNamespace(
        _published=state, max_entries=4, validations=0, checked=checked,
        _runtime=SimpleNamespace(dependencies=SimpleNamespace(
            manifest_still_holds=manifest_still_holds)))

    def validate():
        session.validations += 1

    session._validate = validate
    session._publish = lambda base, staged: SemanticSession._publish(session, base, staged)
    return session


def _reuse(session, invocation, resolved='/resolved'):
    return SemanticSession._verified_reuse(session, session._published, invocation, resolved)


class PublishedManifestKeys(unittest.TestCase):
    def test_miss_records_the_key_it_published_under(self):
        manifest = _Manifest('a')
        state = _Staged('key-a', '/a', _Stored('A'), manifest).onto(_Published(), 4)
        self.assertEqual(dict(state.manifest_keys), {'/a': 'key-a'})
        self.assertEqual(set(state.manifest_keys), set(state.manifests))
        self.assertEqual(manifest.derived, 0)

    def test_new_revision_replaces_the_key_of_its_invocation(self):
        state = _Staged('key-a', '/a', _Stored('A'), _Manifest('a')).onto(_Published(), 4)
        state = _Staged('key-b', '/a', _Stored('B'), _Manifest('b')).onto(state, 4)
        self.assertEqual(dict(state.manifest_keys), {'/a': 'key-b'})
        self.assertEqual(list(state.entries), ['key-b'])

    def test_eviction_drops_the_key_with_its_manifest(self):
        state = _Published()
        for name in ('a', 'b', 'c'):
            state = _Staged('key-' + name, '/' + name, _Stored(name),
                            _Manifest(name)).onto(state, 2)
        self.assertEqual(dict(state.manifest_keys), {'/b': 'key-b', '/c': 'key-c'})
        self.assertEqual(set(state.manifest_keys), set(state.manifests))

    def test_hit_with_a_moved_root_keeps_the_key_with_the_new_manifest(self):
        state = _Staged('key-a', '/a', _Stored('A'), _Manifest('a')).onto(_Published(), 4)
        moved = _Manifest('a-moved', (('lib', '/elsewhere'),))
        after = _Staged('key-a', '/a', manifest=moved).onto(state, 4)
        self.assertIs(after.manifests['/a'], moved)
        self.assertEqual(dict(after.manifest_keys), {'/a': 'key-a'})
        self.assertEqual(after.generation, state.generation + 1)

    def test_ordinary_hit_shares_the_recorded_keys(self):
        state = _Staged('key-a', '/a', _Stored('A'), _Manifest('a')).onto(_Published(), 4)
        after = _Staged('key-a', '/a').onto(state, 4)
        self.assertIs(after.manifest_keys, state.manifest_keys)
        self.assertEqual(after.generation, state.generation)

    def test_clear_and_close_forget_the_keys(self):
        state = _Staged('key-a', '/a', _Stored('A'), _Manifest('a')).onto(_Published(), 4)
        self.assertEqual(dict(state.emptied().manifest_keys), {})
        self.assertEqual(dict(state.emptied(closed=True).manifest_keys), {})


class VerifiedReuseKey(unittest.TestCase):
    def _published(self, manifest):
        return _Staged('key-a', '/a', _Stored('A'), manifest).onto(_Published(), 4)

    def test_warm_hit_does_not_derive_the_key_again(self):
        manifest = _Manifest('a', (('lib', '/root'),))
        session = _session(self._published(manifest), [True, True])
        for _ in range(3):
            session.checked.clear()
            session._runtime.dependencies.manifest_still_holds = (
                lambda held, resolved, log=session.checked: log.append((held, resolved)) or True)
            answer = _reuse(session, '/a')
            self.assertIsInstance(answer, SessionRead)
            self.assertEqual(answer.key, 'key-a')
            self.assertEqual(answer.result, ('A', (('lib', '/root'),)))
            self.assertEqual(answer.generation, session._published.generation)
            # Both the check before the copy and the one after it still ran.
            self.assertEqual(session.checked, [(manifest, '/resolved')] * 2)
        self.assertEqual(manifest.derived, 0)
        self.assertEqual(session._published.hits, 3)
        self.assertEqual(session.validations, 3)

    def test_changed_manifest_is_still_refused(self):
        manifest = _Manifest('a')
        for holds in ([False], [True, False]):
            session = _session(self._published(manifest), holds)
            self.assertIsNone(_reuse(session, '/a'))
            self.assertEqual(len(session.checked), len(holds))
            self.assertEqual(session._published.hits, 0)

    def test_missing_snapshot_is_still_a_fallback(self):
        manifest = _Manifest('a')
        state = self._published(manifest)
        session = _session(state, [])
        # Fault injection, as the publication tests do: the snapshot is gone.
        SemanticSession._entries.fset(session, collections.OrderedDict())
        self.assertEqual(dict(session._published.manifest_keys), {'/a': 'key-a'})
        self.assertIsNone(_reuse(session, '/a'))
        self.assertEqual(session.checked, [])

    def test_unrecorded_key_is_derived_from_the_manifest(self):
        manifest = _Manifest('a')
        state = self._published(manifest)
        bare = _Published(state.generation, state.entries, state.invocations, state.manifests)
        self.assertEqual(dict(bare.manifest_keys), {})
        session = _session(bare, [True, True])
        answer = _reuse(session, '/a')
        self.assertEqual(answer.key, 'key-a')
        self.assertEqual(manifest.derived, 1)

    def test_unknown_invocation_is_not_reused(self):
        session = _session(self._published(_Manifest('a')), [])
        self.assertIsNone(_reuse(session, '/other'))
        self.assertEqual(session.checked, [])

    def test_recorded_key_matches_a_real_manifest_key(self):
        from crank_lang.incremental.semantic_dependencies import DependencyManifest
        manifest = DependencyManifest('/a', '/a', (), (), (), None)
        twin = DependencyManifest('/a', '/a', (), (), (), None)
        state = _Staged(manifest.key, '/a', _Stored('A'), twin).onto(_Published(), 4)
        self.assertEqual(state.manifest_keys['/a'], state.manifests['/a'].key)
        self.assertIsInstance(state.manifest_keys, MappingProxyType)


if __name__ == '__main__':
    unittest.main()
