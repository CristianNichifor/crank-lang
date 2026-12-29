"""Content-keyed reuse of emitted C bodies across private body edits."""
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]

PRELUDE = '''
from pathlib import Path
from unittest.mock import patch
from crank_lang.backends.c import emission_fragments
from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.c.emitted_c import CEmissionSession
from tools.bench.benchmark_semantic_session import compile_fresh_stable

root = Path(__file__).parent
path = root / 'main.crk'
SOURCE = """type Pair { left: i32, right: i32 }
type Triple { a: i32, b: i32, c: i32 }
fn first(pair: Pair) -> i32 { return pair.left }
fn second(pair: Pair) -> i32 { return pair.right }
fn middle(n: i32) -> i32 {
    let triple = Triple { a: n, b: 2, c: 3 }
    return triple.b
}
fn both(pair: Pair) -> i32 { return first(pair) + second(pair) }
fn lone(pair: Pair) -> i32 { return pair.left - pair.right }
fn main() -> i32 {
    return both(Pair { left: 1, right: 2 }) + lone(Pair { left: 3, right: 4 }) + middle(5)
}
"""

LOOP = """type Box { value: i32 }
fn below(i: i32, n: i32) -> bool { return i < n }
fn total(box: Box) -> i32 {
    mut i: i32 = 0
    mut sum: i32 = 0
    while below(i, 100) {
        sum = sum + 1
        i = i + 1
    }
    return sum + box.value
}
fn main() -> i32 { return total(Box { value: 1 }) }
"""

def fresh(profile='hosted'):
    backend = CBackend(compile_fresh_stable(path), profile=profile)
    source, manifest = backend.generate()
    return (source, manifest, backend.native_header,
            tuple(backend.native_modules.items()), backend.native_entry)

def emit(session, profile='hosted'):
    """The bundle, checked against a fresh one, and the bodies written for it."""
    written = []
    capture = emission_fragments._FragmentRecorder.capture
    def observe(recorder, body):
        written.append(recorder._pending and recorder._pending[0][0])
        return capture(recorder, body)
    with patch.object(emission_fragments._FragmentRecorder, 'capture', observe):
        result = session.emit(path, profile=profile)
    assert (result.source, result.manifest, result.native_header,
            tuple(result.native_modules.items()), result.native_entry) == fresh(profile)
    return result, set(written) - {None}

def edit(old, new):
    text = path.read_text()
    assert text.count(old) == 1, old
    path.write_text(text.replace(old, new))
'''


class ContentReuseTests(unittest.TestCase):
    def client(self, body):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'client.py'
            script.write_text(PRELUDE + textwrap.dedent(body))
            result = subprocess.run([sys.executable, '-I', '-S',
                                     str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'), str(script)],
                                    capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_private_edits_write_only_the_body_and_its_readers(self):
        self.client('''
            session = CEmissionSession(reuse_unchanged_bundle=False)
            path.write_text(SOURCE)
            _, cold = emit(session)
            assert {'first', 'second', 'both', 'lone'} <= cold, cold
            _, same = emit(session)
            assert not same, same
            edit('return pair.left }', 'return pair.left + 0 }')
            _, changed = emit(session)
            assert 'first' in changed and not changed & {'second', 'lone', 'middle'}, changed
            # Moving declarations in the file changes no emitted text.
            path.write_text('// a comment\\n\\n' + path.read_text())
            _, moved = emit(session)
            assert not moved, moved
            session.clear()
            assert session._fragments == {} and session._fragment_environment is None
            assert emit(session)[1] == cold
            session.close()
        ''')

    def test_types_first_used_by_an_edited_body_keep_their_order(self):
        self.client('''
            session = CEmissionSession(reuse_unchanged_bundle=False)
            use = 'let triple = Triple { a: n, b: 2, c: 3 }\\n    return triple.b'
            path.write_text(SOURCE.replace('fn lone(pair: Pair) -> i32 { return',
                'fn lone(pair: Pair) -> i32 {\\n    let other = Triple { a: 7, b: 8, c: 9 }\\n    return other.a +'))
            emit(session)
            # lone was the second user; its reused body must declare Triple now.
            edit(use, 'return n')
            result, written = emit(session)
            assert 'lone' not in written, written
            assert 'f_c' in result.source
            edit('return n\\n', use + '\\n')
            emit(session)
            session.close()
        ''')

    def test_interface_layout_and_profile_changes_reuse_nothing(self):
        self.client('''
            session = CEmissionSession(reuse_unchanged_bundle=False)
            path.write_text(SOURCE)
            _, cold = emit(session)
            assert emit(session, 'freestanding')[1] == cold
            assert emit(session)[1] == cold
            edit('b: i32, c: i32 }', 'b: i32, c: i64 }')
            assert emit(session)[1] == cold
            edit('fn second(pair: Pair) -> i32 { return pair.right }',
                 'fn second(pair: Pair) -> i64 { return pair.right as i64 }')
            edit('+ second(pair)', '+ (second(pair) as i32)')
            assert emit(session)[1] >= cold - {'main'}
            session.close()
        ''')

    def test_an_edited_predicate_rewrites_the_loops_it_bounds(self):
        self.client('''
            session = CEmissionSession(reuse_unchanged_bundle=False)
            path.write_text(LOOP)
            emit(session)
            edit('return i < n', 'return i != n')
            _, written = emit(session)
            assert 'total' in written, written
            session.close()
        ''')

    def test_failures_publish_nothing_and_do_not_poison_the_next_request(self):
        self.client('''
            def state():
                return (session._functions._entries, session._bodies, session._environment,
                        session._fragments, session._fragment_environment)
            def unchanged(before):
                return all(old is new for old, new in zip(before, state()))

            session = CEmissionSession(reuse_unchanged_bundle=False)
            path.write_text(SOURCE)
            emit(session)
            before, entries = state(), dict(session._fragments)

            edit('return pair.left }', 'return pair.missing }')
            try: session.emit(path)
            except Exception: pass
            else: raise AssertionError('an invalid program was emitted')
            assert unchanged(before)

            # Fail inside a body, while the emitter reads the observed program.
            edit('return pair.missing }', 'return pair.left + 5 }')
            block = CBackend.block
            def broken(backend, statements):
                if backend._function_emission_reuse is not None:
                    raise RuntimeError('body failed')
                return block(backend, statements)
            with patch.object(CBackend, 'block', broken):
                try: session.emit(path)
                except RuntimeError as error: assert str(error) == 'body failed'
                else: raise AssertionError('injected failure ignored')
            assert unchanged(before) and session._fragments == entries

            # Fail after every body was written.
            with patch.object(CBackend, 'helper_source', side_effect=RuntimeError('bundle failed')):
                try: session.emit(path)
                except RuntimeError as error: assert str(error) == 'bundle failed'
                else: raise AssertionError('injected failure ignored')
            assert unchanged(before) and session._fragments == entries

            _, written = emit(session)
            assert 'first' in written and 'lone' not in written, written
            session.close()
        ''')

    def test_task_bodies_are_never_cached_by_content(self):
        from crank_lang.backends.c.emission_fragments import _content
        from crank_lang.frontend.frontend import Node, Token
        near, far = (Token('id', 'x', at, at + 1, at, 1, 'a.crk') for at in (1, 90))
        self.assertEqual(_content(Node('name', near, 'x')), _content(Node('name', far, 'x')))
        self.assertNotEqual(_content(Node('name', near, 'x')), _content(Node('name', near, 'y')))
        self.assertNotEqual(_content(Node('literal', near, 1)), _content(Node('literal', near, True)))
        self.assertFalse(_content(Node('name', near, 'x'))[1])
        self.assertTrue(_content(Node('call', near, None, [], {'task_spawn': True}))[1])
        shared = Node('literal', near, 1)
        self.assertEqual(_content([shared, shared]),
                         _content([Node('literal', near, 1), Node('literal', near, 1)]))
        cyclic = Node('name', near, 'x')
        cyclic.children.append(cyclic)
        self.assertIsNone(_content(cyclic))

    def test_reads_of_the_program_are_recorded(self):
        from crank_lang.backends.c.emission_fragments import _ObservedFunctions
        functions = _ObservedFunctions({'a': 1, 'b': 2, 'c': 3})
        self.assertIn('a', functions)
        self.assertEqual((functions['b'], functions.get('c'), functions.get('d')), (2, 3, None))
        self.assertEqual((list(functions.read), functions.whole), (['b', 'c'], False))
        functions.begin()
        list(functions.values())
        self.assertTrue(functions.whole)


if __name__ == '__main__':
    unittest.main()
