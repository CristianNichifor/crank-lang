"""Bounded semantic-session snapshot supersession contracts."""
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]


class SemanticSessionEvictionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def client(self, body):
        script = self.root / 'client.py'
        script.write_text(
            'from pathlib import Path\n'
            'from crank_lang.incremental.semantic_session import SemanticSession, CompilerDrift\n'
            'root = Path(__file__).parent\n' + textwrap.dedent(body)
        )
        result = subprocess.run(
            [sys.executable, '-I', '-S', str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'), str(script)],
            capture_output=True, text=True, timeout=90,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_many_successful_edits_supersede_prior_snapshot_for_same_invocation(self):
        self.client('''
            from tools.bench.benchmark_semantic_session import canonical_ir_sha256
            path = root / 'main.crk'
            session = SemanticSession(max_entries=4)
            fingerprints = []
            for value in range(1, 8):
                path.write_text(f'fn main()->i32{{return {value}}}')
                result = session.compile(path)
                fingerprints.append(canonical_ir_sha256(result))
                assert len(set(fingerprints)) == value
                assert session.size == 1, session.size
                assert len(session._entry_invocations) == 1
                key, = session._entries
                assert session._entry_invocations[key] == str(path.absolute())
            assert (session.hits, session.misses) == (0, 7)
        ''')

    def test_distinct_invocations_keep_lru_entries_and_clean_evicted_metadata(self):
        self.client('''
            paths = [root / f'{name}.crk' for name in ('a', 'b', 'c')]
            for number, path in enumerate(paths):
                path.write_text(f'fn main()->i32{{return {number}}}')
            session = SemanticSession(max_entries=2)
            session.compile(paths[0])
            session.compile(paths[1])
            session.compile(paths[0])  # Refresh A before inserting C.
            session.compile(paths[2])
            assert session.size == 2
            assert set(session._entry_invocations.values()) == {
                str(paths[0].absolute()), str(paths[2].absolute())
            }
            assert len(session._entry_invocations) == session.size
            assert (session.hits, session.misses) == (1, 3)
            session.compile(paths[1])
            assert session.size == 2
            assert set(session._entry_invocations.values()) == {
                str(paths[1].absolute()), str(paths[2].absolute())
            }
            assert (session.hits, session.misses) == (1, 4)
        ''')

    def test_failed_edit_and_snapshot_copy_preserve_prior_success(self):
        self.client('''
            import copy
            from collections import OrderedDict
            from unittest.mock import patch
            from crank_lang.frontend.frontend import Fault
            from crank_lang.ir.ir import ProgramIR
            path = root / 'main.crk'
            original_source = 'fn main()->i32{return 7}'
            path.write_text(original_source)
            session = SemanticSession(max_entries=2)
            expected = session.compile(path).dump()
            old_key, = session._entries
            old_snapshot = session._entries[old_key]
            before = (session.hits, session.misses, session.size)

            path.write_text('fn main()->i32{return true}')
            try:
                session.compile(path)
            except Fault:
                pass
            else:
                raise AssertionError('invalid edited source compiled')
            assert list(session._entries) == [old_key]
            assert session._entries[old_key] is old_snapshot
            assert session._entry_invocations[old_key] == str(path.absolute())
            assert (session.hits, session.misses, session.size) == before

            path.write_text('fn main()->i32{return 9}')
            from crank_lang.incremental.semantic_session import _Snapshot
            class SnapshotFailure(Exception):
                pass
            def fail_program_snapshot(self, value, shared):
                assert type(value) is ProgramIR
                raise SnapshotFailure('snapshot failed')
            with patch.object(_Snapshot, '__init__', fail_program_snapshot):
                try:
                    session.compile(path)
                except SnapshotFailure:
                    pass
                else:
                    raise AssertionError('failed snapshot was published')
            assert list(session._entries) == [old_key]
            assert session._entries[old_key] is old_snapshot
            assert session._entry_invocations[old_key] == str(path.absolute())
            assert (session.hits, session.misses, session.size) == before

            class PublicationFailure(OrderedDict):
                def copy(self):
                    raise MemoryError('index staging failed')
            session._entries = PublicationFailure(session._entries)
            try:
                session.compile(path)
            except MemoryError:
                pass
            else:
                raise AssertionError('failed publication replaced the previous snapshot')
            assert list(session._entries) == [old_key]
            assert session._entries[old_key] is old_snapshot
            assert session._entry_invocations[old_key] == str(path.absolute())
            assert (session.hits, session.misses, session.size) == before

            path.write_text(original_source)
            assert session.compile(path).dump() == expected
            assert (session.hits, session.misses, session.size) == (1, 1, 1)
        ''')

    def test_symlink_retarget_supersedes_same_invocation_but_real_path_is_separate(self):
        self.client('''
            from tools.bench.benchmark_semantic_session import canonical_ir_sha256
            first = root / 'first.crk'
            second = root / 'second.crk'
            invocation = root / 'entry.crk'
            first.write_text('fn main()->i32{return 1}')
            second.write_text('fn main()->i32{return 2}')
            invocation.symlink_to(first)
            session = SemanticSession(max_entries=4)
            one = session.compile(invocation)
            one_fingerprint = canonical_ir_sha256(one)
            first_key, = session._entries
            invocation.unlink()
            invocation.symlink_to(second)
            two = session.compile(invocation)
            assert canonical_ir_sha256(two) != one_fingerprint
            assert session.size == 1
            alias_key, = session._entries
            assert alias_key != first_key
            assert session._entry_invocations[alias_key] == str(invocation.absolute())

            session.compile(first)  # A separate invocation path is a separate family.
            assert session.size == 2
            assert set(session._entry_invocations.values()) == {
                str(invocation.absolute()), str(first.absolute())
            }
        ''')

    def test_clear_and_close_remove_invocation_metadata(self):
        self.client('''
            first = root / 'first.crk'
            second = root / 'second.crk'
            first.write_text('fn main()->i32{return 1}')
            second.write_text('fn main()->i32{return 2}')
            session = SemanticSession(max_entries=3)
            session.compile(first)
            session.compile(second)
            assert len(session._entry_invocations) == 2
            session.clear()
            assert session.size == 0
            assert session._entry_invocations == {}
            session.compile(first)
            assert session.size == 1
            session.close()
            assert session.size == 0
            assert session._entry_invocations == {}
            try:
                session.compile(first)
            except CompilerDrift:
                pass
            else:
                raise AssertionError('closed session remained usable')
        ''')


if __name__ == '__main__':
    unittest.main()
