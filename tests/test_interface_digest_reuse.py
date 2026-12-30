"""Interface digests of unchanged modules are reused only for equal source and spans."""
from hashlib import sha256
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from crank_lang.incremental import incremental_functions  # noqa: E402
from crank_lang.incremental.incremental_functions import _Entries, _interface_revision  # noqa: E402


def declaration(module, name, start, end, signature='a' * 64):
    return SimpleNamespace(
        declaration_id=SimpleNamespace(module_path=module, namespace='value', kind='fn', name=name),
        ambiguous=False, start=start, end=end, signature_sha256=signature)


def request(modules):
    """A loader and program for {module: (source, declarations)}; every declaration is concrete."""
    loader = SimpleNamespace(
        modules=dict.fromkeys(modules),
        sources={name: source for name, (source, _) in modules.items()},
        module_identities={name: SimpleNamespace(module_path=name, declarations=tuple(found))
                           for name, (_, found) in modules.items()})
    program = SimpleNamespace(children=[
        SimpleNamespace(kind='fn', attrs={'source_declaration_id': (
            name, 'value', 'fn', item.declaration_id.name)})
        for name, (_, found) in modules.items() for item in found])
    return loader, program


def base():
    return {'one': ('head AAAA mid BBBB tail', [declaration('one', 'a', 5, 9), declaration('one', 'b', 14, 18)]),
            'two': ('other CCCC \u00e9nd', [declaration('two', 'c', 6, 10)])}


class InterfaceDigestTests(unittest.TestCase):
    def warm(self):
        kept = {}
        revision = _interface_revision(*request(base()), None, kept)
        self.assertEqual(revision, _interface_revision(*request(base())))
        self.assertEqual(list(kept), ['one', 'two'])
        return revision, kept

    def compare(self, modules, held):
        """(revision, records, modules hashed) with held records; equal to a revision without them."""
        kept = {}
        with patch.object(incremental_functions, 'sha256', wraps=sha256) as hashed:
            revision = _interface_revision(*request(modules), held, kept)
        self.assertEqual(revision, _interface_revision(*request(modules)))
        return revision, kept, hashed.call_count

    def test_only_changed_modules_are_hashed(self):
        revision, held = self.warm()
        same, kept, hashed = self.compare(base(), held)
        self.assertEqual((same, hashed), (revision, 0))
        self.assertTrue(all(kept[name] is held[name] for name in held))

        body = base()
        body['one'] = (body['one'][0].replace('AAAA', 'XXXX'), body['one'][1])
        same, kept, hashed = self.compare(body, held)
        self.assertEqual((same, hashed), (revision, 1))
        self.assertIs(kept['two'], held['two'])

        trivia = base()
        trivia['one'] = (trivia['one'][0].replace('tail', 'TAIL'), trivia['one'][1])
        changed, _, hashed = self.compare(trivia, held)
        self.assertEqual(hashed, 1)
        self.assertNotEqual(changed[0], revision[0])
        self.assertEqual(changed[1], revision[1])

    def test_equal_source_with_other_spans_misses(self):
        revision, held = self.warm()
        source, (first, second) = base()['one']
        for found in ([first], [declaration('one', 'a', 5, 8), second],
                      [declaration('one', 'a', 5, 9, 'b' * 64), second]):
            changed, _, hashed = self.compare({**base(), 'one': (source, found)}, held)
            self.assertEqual(hashed, 1)
            self.assertNotEqual(changed[0], revision[0])

    def test_module_order_and_removal_follow_the_request(self):
        revision, held = self.warm()
        changed, kept, hashed = self.compare(dict(reversed(base().items())), held)
        self.assertEqual((changed, hashed), (revision[::-1], 0))
        self.assertEqual(list(kept), ['two', 'one'])
        _, kept, _ = self.compare({'two': base()['two']}, held)
        self.assertEqual(list(kept), ['two'])

    def test_held_records_do_not_bypass_validation(self):
        _, held = self.warm()
        source, (first, second) = base()['one']
        for found in ([second, first], [declaration('one', 'a', 5, len(source) + 1)],
                      [declaration('one', 'a', 9, 5)]):
            self.assertIsNone(_interface_revision(*request({**base(), 'one': (source, found)}), held, {}))
        loader, program = request(base())
        loader.module_identities['one'].module_path = 'elsewhere'
        self.assertIsNone(_interface_revision(loader, program, held, {}))
        loader, program = request(base())
        del loader.module_identities['two']
        self.assertIsNone(_interface_revision(loader, program, held, {}))
        loader, program = request(base())
        del loader.sources['two']
        self.assertIsNone(_interface_revision(loader, program, held, {}))

    def test_clear_drops_the_records(self):
        entries = _Entries()
        self.assertIsNone(entries.interfaces)
        entries.interfaces = {'one': ('', (), '')}
        entries.clear()
        self.assertIsNone(entries.interfaces)

    def test_session_publishes_records_with_a_successful_request(self):
        body = '''
            from pathlib import Path
            from crank_lang.incremental.incremental_functions import FunctionReuseSession, _interface_revision
            from crank_lang.incremental.semantic_dependencies import _RecordingLoader
            from crank_lang.frontend.modules import ModuleLoader
            from crank_lang.frontend.frontend import Fault
            from crank_lang.ir.ir import lower
            from crank_lang.backends.c.backend import CBackend
            from tools.bench.edit_support import canonical_ir_sha256

            root = Path(__file__).parent
            main = root / 'main.crk'
            FILES = {
                'shared': 'module shared\\n'
                          'pub type Pair { first:i32, second:i32 }\\n'
                          'export fn sum(pair:ref Pair)->i32 { return pair.first + pair.second }\\n',
                'left': 'module left\\n'
                        'import shared.{Pair,sum}\\n'
                        'export fn left_total(a:i32)->i32 '
                        '{ let pair = Pair {first:a,second:2} return sum(ref pair) }\\n',
                'main': 'import left.{left_total}\\nfn main()->i32 { return left_total(3) }\\n',
            }

            def write(**edits):
                for name, text in FILES.items():
                    if name in edits:
                        old, new = edits[name]
                        assert old in text, (name, old)
                        text = text.replace(old, new)
                    (root / f'{name}.crk').write_text(text)

            def output(ir):
                return canonical_ir_sha256(ir), CBackend(ir).generate()

            def compile(session):
                """The published records by module, after checking them and the output."""
                ir = session.compile(main).ir
                _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(main)
                assert not diagnostics, diagnostics
                assert output(ir) == output(lower(checker, stable_bindings=True))
                loader = _RecordingLoader(stable_identities=True)
                records = session._entries.interfaces
                assert tuple((name, record[2]) for name, record in records.items()) == \\
                    _interface_revision(loader, loader.discover(str(main)))
                return {Path(name).stem: record for name, record in records.items()}

            def reused(before, after):
                return {name for name in after if after[name] is before.get(name)}

            write()
            session = FunctionReuseSession()
            cold = compile(session)
            assert set(cold) == set(FILES)
            assert reused(cold, compile(session)) == set(FILES)

            write(shared=('return pair.first + pair.second', 'return pair.second + pair.first'))
            edited = compile(session)
            assert reused(cold, edited) == {'left', 'main'}
            assert edited['shared'][2] == cold['shared'][2]

            write(shared=('second:i32 }', 'second:i32, third:i32 }'), left=('second:2}', 'second:2,third:0}'))
            layout = compile(session)
            assert reused(edited, layout) == {'main'}
            assert layout['shared'][2] != edited['shared'][2]

            published, records = session._entries, session._entries.interfaces
            write(shared=('second:i32 }', 'second:i64 }'))
            try: session.compile(main)
            except Fault: pass
            else: raise AssertionError('expected a diagnostic')
            assert session._entries is published and published.interfaces is records

            write()
            compile(session)
            session.clear()
            assert session._entries.interfaces is None
            assert set(compile(session)) == set(FILES)
            session.close()
            assert session._entries.interfaces is None
        '''
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'client.py'
            script.write_text(textwrap.dedent(body))
            result = subprocess.run(
                [sys.executable, '-I', '-S',
                 str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'), str(script)],
                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
