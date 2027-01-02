"""The compact content keys of emitted C fragments say all that the plain ones said."""
import io
from pathlib import Path
import pickle
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from crank_lang.backends.c import emission_fragments
from crank_lang.backends.c.emission_fragments import _content
from crank_lang.frontend.frontend import Node, Token, Ty


ROOT = Path(__file__).resolve().parents[1]

PRELUDE = '''
from pathlib import Path
import pickle
from hashlib import sha256
from unittest.mock import patch
from crank_lang.backends.c import emission_fragments
from crank_lang.backends.c.backend import CBackend
from crank_lang.backends.c.emitted_c import CEmissionSession
from crank_lang.frontend.frontend import Token
from tools.bench.edit_support import compile_fresh_stable

root = Path(__file__).parent
path = root / 'main.crk'
shapes = root / 'shapes.crk'
SHAPES = """pub type Pair { left: i32, right: i32 }
pub type Wide { a: i32, b: i64 }
pub fn first(pair: Pair) -> i32 { return pair.left }
pub fn second(pair: Pair) -> i32 { return pair.right }
"""
MAIN = """import shapes.{Pair, Wide, first, second}
fn both(pair: Pair) -> i32 { return first(pair) + second(pair) }
fn lone(pair: Pair) -> i32 { return pair.left - pair.right }
fn wide(n: i32) -> i32 {
    let value = Wide { a: n, b: 2 }
    return value.a
}
fn main() -> i32 {
    return both(Pair { left: 1, right: 2 }) + lone(Pair { left: 3, right: 4 }) + wide(5)
}
"""

def plain(value):
    """The reference key: every object with its class path, every token with its file."""
    data = []
    class Sink:
        def write(self, part):
            data.append(bytes(part))
    try:
        pickler = pickle.Pickler(Sink(), protocol=pickle.HIGHEST_PROTOCOL)
        pickler.fast = True
        pickler.dispatch_table = {Token: lambda t: (tuple, ((t.kind, t.text, t.file),))}
        pickler.dump(value)
    except (RecursionError, pickle.PickleError, TypeError, AttributeError, ValueError):
        return None
    data = b''.join(data)
    return sha256(data).digest(), b'task' in data

compact = emission_fragments._content
forward, backward = {}, {}

def checked(value):
    """The compact key, which must separate contents exactly as the plain key does."""
    new, old = compact(value), plain(value)
    assert (new is None) == (old is None)
    if new is not None:
        assert new[1] == old[1]
        assert forward.setdefault(old, new) == new and backward.setdefault(new, old) == old
    return new
emission_fragments._content = checked

def emit(session, profile='hosted'):
    """The bodies written for a bundle that matched a fresh one."""
    written = []
    capture = emission_fragments._FragmentRecorder.capture
    def observe(recorder, body):
        written.append(recorder._pending and recorder._pending[0][0])
        return capture(recorder, body)
    with patch.object(emission_fragments._FragmentRecorder, 'capture', observe):
        result = session.emit(path, profile=profile)
    backend = CBackend(compile_fresh_stable(path), profile=profile)
    source, manifest = backend.generate()
    assert (result.source, result.manifest, result.native_header,
            tuple(result.native_modules.items()), result.native_entry) == (
        source, manifest, backend.native_header, tuple(backend.native_modules.items()), backend.native_entry)
    return {name.rsplit('__', 1)[-1] for name in written if name}

def edit(file, old, new):
    text = file.read_text()
    assert text.count(old) == 1, old
    file.write_text(text.replace(old, new))

path.write_text(MAIN)
shapes.write_text(SHAPES)
session = CEmissionSession(reuse_unchanged_bundle=False)
cold = emit(session)
assert {'first', 'second', 'both', 'lone', 'wide'} <= cold, cold
assert not emit(session)
'''


def token(text='x', file='a.crk', at=1):
    return Token('id', text, at, at + 1, at, 1, file)


def name(text='x', file='a.crk', **attrs):
    return Node('name', token(text, file), text, [], attrs)


def decoded(value, *, inline_declaration=False):
    """value, read back from the bytes its key is a digest of."""
    data = io.BytesIO()

    class Sink(emission_fragments._ContentDigest):
        def write(self, part):
            data.write(part)
            return super().write(part)
    with patch.object(emission_fragments, '_ContentDigest', Sink):
        if _content(value, inline_declaration=inline_declaration) is None:
            raise AssertionError('no digest')
    file = None
    root = []

    def read_token(kind, text, *named):
        nonlocal file
        if named:
            file, = named
        if not root: root.append(file)
        return Token(kind, text, 0, 0, 0, 0, file)

    def read_node(*fields):
        if len(fields) == 5: return Node(*fields)
        kind, tag, text, value, children, attrs = fields
        return Node(kind, Token(tag, text, 0, 0, 0, 0, root[0]), value, children, attrs)

    data.seek(0)
    unpickler = pickle._Unpickler(data)  # The C one drops a memo it is given.
    unpickler.memo = dict(enumerate((read_node if inline_declaration else Node, read_token, Ty)))
    return unpickler.load()


def unplaced(value):
    """value with every token at position zero."""
    if type(value) is Token:
        return Token(value.kind, value.text, 0, 0, 0, 0, value.file)
    if type(value) is Node:
        return Node(value.kind, unplaced(value.token), unplaced(value.value),
                    unplaced(value.children), unplaced(value.attrs))
    if type(value) in (list, tuple):
        return type(value)(map(unplaced, value))
    if type(value) is dict:
        return {key: unplaced(item) for key, item in value.items()}
    return value


class ContentKeyTests(unittest.TestCase):
    def test_the_bytes_of_a_program_read_back_as_the_program(self):
        from crank_lang.frontend.modules import ModuleLoader
        from crank_lang.ir.ir import lower
        entry = ROOT / 'benchmarks/edit-reuse/workload/main.crk'
        _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(entry)
        self.assertFalse(diagnostics)
        program = lower(checker, stable_bindings=True)
        declarations = [*program.functions.values(), *program.records.values()]
        self.assertGreater(len(declarations), 100)
        for declaration in declarations:
            content = emission_fragments._declaration_content(declaration)
            expected = unplaced(content)
            self.assertEqual(decoded(content), expected, declaration.value)
            self.assertEqual(decoded(content, inline_declaration=True), expected, declaration.value)

    def test_inline_tokens_preserve_the_file_of_loose_and_mixed_tokens(self):
        node = name(file="task.crk")
        node.children = [name(file=f) for f in ("a", "task.crk", "a", "", "task.crk")]
        node.attrs["loose"] = [token(file=""), token(file="b")]
        content = emission_fragments._declaration_content(node)
        self.assertEqual(decoded(content, inline_declaration=True), unplaced(content))
        self.assertTrue(_content(content, inline_declaration=True)[1])

    def test_an_omitted_file_is_the_file_of_the_token_before_it(self):
        def files(*names):
            return [name(file=file) for file in names]
        layouts = [files(*names) for names in (
            'aaa', 'aab', 'aba', 'abb', 'baa', 'bab', 'bba', 'bbb')]
        layouts += [files('', 'a', 'a'), files('', '', 'a'), files('a', '', ''), files('a', 'a')]
        self.assertEqual(len({_content(layout) for layout in layouts}), len(layouts))
        for layout in layouts:
            self.assertEqual(decoded(layout), unplaced(layout))
        # Each digest starts without a file, whatever the last one ended with.
        self.assertEqual(_content(files('b')), _content(files('b')))
        self.assertNotEqual(_content(files('a')), _content(files('b')))

    def test_a_task_is_seen_in_a_file_name_that_later_tokens_omit(self):
        self.assertTrue(_content([name(file='task.crk'), name(file='task.crk')])[1])
        self.assertTrue(_content(Ty('capability', size='task.Cancel'))[1])
        self.assertFalse(_content([name(), Ty('i32')])[1])

    def test_short_type_keys_omit_only_trailing_defaults(self):
        item = Ty("i32")
        view = Ty("slice", item)
        values = [item, view, Ty("array", view, 0), Ty("fn", view, args=(item,)),
                  Ty("array", view, False), Ty("array", view), Ty("i32", args=[])]
        self.assertEqual(len({_content(ty) for ty in values}), len(values))
        self.assertEqual([len(emission_fragments._type_content(ty)[1]) for ty in values],
                         [1, 2, 3, 4, 3, 2, 4])
        self.assertEqual(decoded(values), values)
        content = emission_fragments._declaration_content(name(types=values))
        self.assertEqual(decoded(content, inline_declaration=True), unplaced(content))

    def test_equal_fields_of_different_classes_have_different_keys(self):
        ty = Ty('i32')
        fields = (ty.name, ty.elem, ty.size, ty.args)
        node = name()
        values = [ty, fields, list(fields), node, (node.kind, node.token, node.value, node.children, node.attrs),
                  node.token, ('id', 'x', 'a.crk'), Ty('i32', size=0), Ty('i32', size=False), Ty('slice', ty),
                  Ty('slice', args=(ty,)), name(resolved=ty), name(resolved='i32')]
        self.assertEqual(len({_content(value) for value in values}), len(values))

    def test_state_outside_the_fields_reaches_the_key(self):
        for plain, marked in ((name(), name()), (Ty('i32'), Ty('i32'))):
            vars(marked)['extra'] = 1
            other = type(marked)(**{key: item for key, item in vars(plain).items()})
            vars(other)['extra'] = 2
            keys = {_content(value) for value in (plain, marked, other)}
            self.assertEqual(len(keys), 3)
            self.assertNotIn(None, keys)

    def test_keys_do_not_depend_on_shared_objects(self):
        node, ty = name(resolved=Ty('i32')), Ty('i32')
        self.assertEqual(_content([node, node, ty, ty]),
                         _content([name(resolved=Ty('i32')), name(resolved=Ty('i32')), Ty('i32'), Ty('i32')]))

    def test_content_without_a_canonical_form_has_no_key(self):
        cyclic = name()
        cyclic.attrs['self'] = [cyclic]
        self.assertIsNone(_content(cyclic))
        self.assertIsNone(_content(name(callback=lambda: None)))

    def test_a_node_without_a_field_is_not_the_node_with_its_default(self):
        incomplete = name()
        del incomplete.attrs
        self.assertNotIn(_content(incomplete), (None, _content(name())))


class FragmentSessionTests(unittest.TestCase):
    def client(self, body):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'client.py'
            script.write_text(PRELUDE + textwrap.dedent(body) + 'session.close()\n')
            result = subprocess.run([sys.executable, '-I', '-S',
                                     str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'), str(script)],
                                    capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_private_edits_and_moved_declarations(self):
        self.client('''
            edit(shapes, 'return pair.left }', 'return pair.left + 0 }')
            written = emit(session)
            assert 'first' in written and not written & {'second', 'lone', 'wide'}, written
            # Going back is an edit too: only the last request is retained.
            edit(shapes, 'return pair.left + 0 }', 'return pair.left }')
            assert 'first' in emit(session)
            # A new position in the same file is not new content.
            shapes.write_text('// moved\\n\\n' + shapes.read_text())
            assert not emit(session)
            # A new order is a new environment.
            line = 'fn lone(pair: Pair) -> i32 { return pair.left - pair.right }\\n'
            edit(path, line, '')
            path.write_text(path.read_text() + line)
            assert emit(session) == cold
            # So is a new module for a declaration.
            line = 'pub fn second(pair: Pair) -> i32 { return pair.right }\\n'
            edit(shapes, line, '')
            edit(path, ', second}', '}')
            path.write_text(path.read_text() + line.removeprefix('pub '))
            assert 'second' in emit(session)
            assert not emit(session)
        ''')

    def test_layout_interface_and_option_changes(self):
        self.client('''
            edit(shapes, 'a: i32, b: i64 }', 'a: i32, b: i32 }')
            assert emit(session) == cold
            assert emit(session, 'freestanding') == cold
            assert not emit(session, 'freestanding')
            assert emit(session) == cold
            # The declaration of a type moves after the other: the C keeps its order.
            shapes.write_text(''.join(sorted(shapes.read_text().splitlines(True), reverse=True)))
            emit(session)
            assert not emit(session)
            edit(shapes, 'fn second(pair: Pair) -> i32 { return pair.right }',
                 'fn second(pair: Pair) -> i64 { return pair.right as i64 }')
            edit(path, '+ second(pair)', '+ (second(pair) as i32)')
            assert emit(session) >= cold - {'main'}
        ''')

    def test_failures_publish_nothing(self):
        self.client('''
            def state():
                return (session._functions._entries, session._bodies, session._environment,
                        session._fragments, session._fragment_environment)
            before, entries = state(), dict(session._fragments)

            def rejected(error, message=None):
                try:
                    session.emit(path)
                except error as caught:
                    assert message is None or str(caught) == message, caught
                else:
                    raise AssertionError('a failure was ignored')
                assert all(old is new for old, new in zip(before, state()))
                assert session._fragments == entries

            edit(shapes, 'return pair.left }', 'return pair.none }')
            rejected(Exception)
            edit(shapes, 'return pair.none }', 'return pair.left + 5 }')
            # A key fails after some fragments of the request were staged.
            left = [4]
            def broken(value):
                left[0] -= 1
                if not left[0]: raise MemoryError('key failed')
                return checked(value)
            with patch.object(emission_fragments, '_content', broken):
                rejected(MemoryError, 'key failed')
            with patch.object(CBackend, 'helper_source', side_effect=RuntimeError('bundle failed')):
                rejected(RuntimeError, 'bundle failed')
            written = emit(session)
            assert 'first' in written and not written & {'second', 'lone', 'wide'}, written

            # Without keys every body is written, correctly, and none is retained.
            with patch.object(emission_fragments, '_content', lambda value: None):
                emit(session)
            assert not session._fragments and session._fragment_environment is None
            assert emit(session) == cold
            assert not emit(session)
        ''')


if __name__ == '__main__':
    unittest.main()
