"""Selected dependency summaries are extracted on demand and stay exact.

A reuse session asks for the summaries of a few functions. Calls, layouts and
checked facts are extracted for those and the functions they reach. Each
summary must equal the one from a whole-program extraction, and an edit must
change the summaries of exactly the edited function and its callers.
"""
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Ty
from crank_lang.frontend.modules import ModuleLoader
from crank_lang.incremental import checked_dependencies as dependencies
from crank_lang.incremental.checked_dependencies import (
    _checked_function_dependencies, checked_function_dependencies)
from crank_lang.ir.ir import lower

ROOT = Path(__file__).resolve().parents[1]
SOURCE = '''type Pair { first: i32, second: i32 }
fn leaf(n: i32) -> i32 { return n + 1 }
fn middle(n: i32) -> i32 { return leaf(n) * 2 }
fn top(n: i32) -> i32 { return middle(n) - 3 }
fn reader(pair: Pair) -> i32 { return pair.first }
fn even(n: i32) -> bool { if n == 0 { return true } return odd(n - 1) }
fn odd(n: i32) -> bool { if n == 0 { return false } return even(n - 1) }
fn alone(n: i32) -> i32 { return n + 7 }
fn main() -> i32 { return top(1) + reader(Pair { first: 1, second: 2 }) + alone(4) }
'''


def _lower(path):
    _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(path)
    if diagnostics:
        raise AssertionError([item.message for item in diagnostics])
    return lower(checker, stable_bindings=True)


def _only(*names):
    return lambda name, function: name in names


class DependencyCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'main.crk'

    def lower(self, source):
        self.path.write_text(source)
        return _lower(self.path)

    def extracted(self, ir, select):
        """The summaries, and the functions whose facts and layouts were extracted."""
        with patch.object(dependencies, '_checked_facts', wraps=dependencies._checked_facts) as facts, \
                patch.object(dependencies, '_layout_dependencies',
                             wraps=dependencies._layout_dependencies) as layouts:
            result = _checked_function_dependencies(ir, select=select)
        names = [call.args[0].value for call in facts.call_args_list]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(layouts.call_count, len(names))
        return result, set(names)


class SelectedExtractionTests(DependencyCase):
    def test_only_selected_and_reached_functions_are_extracted(self):
        ir = self.lower(SOURCE)
        full = checked_function_dependencies(ir)
        for wanted, reached in (
                ((), set()), (('alone',), {'alone'}), (('middle',), {'middle', 'leaf'}),
                (('top', 'alone'), {'top', 'middle', 'leaf', 'alone'}),
                (('odd',), {'odd', 'even'}),
                (('main',), {'main', 'top', 'middle', 'leaf', 'reader', 'alone'})):
            with self.subTest(wanted=wanted):
                result, names = self.extracted(ir, _only(*wanted))
                self.assertEqual(names, reached)
                self.assertEqual(result, {name: full[name] for name in full if name in wanted})
        self.assertEqual(self.extracted(ir, None), (full, set(ir.functions)))

    def test_every_single_selection_matches_the_whole_program(self):
        for name in ('record-buffer.crk', 'storage-collections.crk', 'views.crk'):
            ir = _lower(ROOT / 'examples' / name)
            full = checked_function_dependencies(ir)
            self.assertEqual(list(full), list(ir.functions))
            for function in ir.functions:
                with self.subTest(name=name, function=function):
                    selected = _checked_function_dependencies(ir, select=_only(function))
                    self.assertEqual(repr(selected), repr({function: full[function]}))

    def test_fallback_evidence_is_kept_from_reached_functions_and_global_identity(self):
        ir = self.lower(SOURCE)
        ir.functions['leaf'].attrs['mutable'] = object()
        full = checked_function_dependencies(ir)
        self.assertEqual(full['leaf'].fallback_reasons, (
            'unsupported checked function attribute: mutable', 'unsupported checked node attribute: mutable'))
        for name in ('leaf', 'middle', 'top', 'main', 'alone'):
            selected = _checked_function_dependencies(ir, select=_only(name))
            self.assertEqual(selected, {name: full[name]})
            self.assertEqual(selected[name].whole_program_fallback, name != 'alone')
        # The other owner of a duplicate identity is neither selected nor reached.
        ir = self.lower(SOURCE)
        for key in ('source_declaration_id', 'function_instance_id'):
            ir.functions['reader'].attrs[key] = ir.functions['alone'].attrs[key]
        selected, names = self.extracted(ir, _only('alone'))
        self.assertEqual(names, {'alone'})
        self.assertEqual(selected['alone'].fallback_reasons, ('duplicate function instance identity',))

    def test_malformed_metadata_in_an_unreached_function_still_raises_first(self):
        ir = self.lower(SOURCE)
        ir.functions['reader'].attrs['metadata'] = Ty('i32', args=None)
        asked = []
        with self.assertRaises(TypeError):
            _checked_function_dependencies(ir, select=lambda name, function: asked.append(name))
        self.assertEqual(asked, [])

    def test_digest_check_accepts_exactly_lowercase_sha256_text(self):
        class Text(str):
            pass
        good = '0123456789abcdef' * 4
        self.assertTrue(dependencies._is_digest(good))
        for value in (None, b'a' * 64, '', good[:-1], good + '0', good.upper(), Text(good),
                      'g' + good[1:], good[:-1] + 'g', good[:30] + ' ' + good[31:],
                      good[:-1] + '\n', good[:-1] + '\u0661', list(good)):
            with self.subTest(value=value):
                self.assertFalse(dependencies._is_digest(value))


class InvalidationTests(DependencyCase):
    def changed(self, old, new):
        self.assertEqual(SOURCE.count(old), 1)
        before = checked_function_dependencies(self.lower(SOURCE))
        after = checked_function_dependencies(self.lower(SOURCE.replace(old, new)))
        self.assertEqual(before.keys(), after.keys())
        return {name for name in before if before[name] != after[name]}

    def test_a_private_body_edit_changes_only_its_function_and_callers(self):
        self.assertEqual(self.changed('n + 7', 'n + 8'), {'alone', 'main'})
        self.assertEqual(self.changed('n + 1', 'n + 2'), {'leaf', 'middle', 'top', 'main'})
        self.assertEqual(self.changed('- 3', '- 4'), {'top', 'main'})
        self.assertEqual(self.changed('return false', 'return true '), {'odd', 'even'})

    def test_signature_and_layout_edits_reach_their_users(self):
        self.assertEqual(self.changed('second: i32', 'second: u32'), {'reader', 'main'})
        self.assertEqual(self.changed('odd(n: i32)', 'odd( n:i32)') & {'leaf', 'alone', 'main'}, set())

    def test_a_moved_declaration_changes_its_own_location_only_after_the_edit(self):
        # Diagnostics use positions, so every function after the edit changes.
        self.assertEqual(self.changed('n + 7 }', 'n +  7 }'), {'alone', 'main'})
        self.assertEqual(self.changed('* 2 }', '* 2\n}'),
                         {'middle', 'top', 'reader', 'even', 'odd', 'alone', 'main'})


class SessionTests(unittest.TestCase):
    def test_a_session_reuses_an_unrelated_leaf_and_emits_fresh_output(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'client.py'
            script.write_text(textwrap.dedent('''
                from pathlib import Path
                from crank_lang.backends.c.backend import CBackend
                from crank_lang.frontend.modules import ModuleLoader
                from crank_lang.incremental import checked_dependencies
                from crank_lang.incremental.incremental_functions import FunctionReuseSession
                from crank_lang.ir.ir import lower
                entry = Path(__file__).parent / 'main.crk'
                source = """type Pair { first: i32, second: i32 }
                fn leaf(n: i32) -> i32 { return n + 1 }
                fn total(pair: Pair) -> i32 { return leaf(pair.first) + 5 }
                fn other(n: i32) -> i32 { return n * 3 }
                fn main() -> i32 { return total(Pair { first: 1, second: 2 }) + other(2) }
                """
                facts, extracted = checked_dependencies._checked_facts, []
                def record(function, *rest):
                    extracted.append(function.value)
                    return facts(function, *rest)
                checked_dependencies._checked_facts = record
                session, snapshots = FunctionReuseSession(), {}
                for text, kept in ((source, set()), (source.replace('+ 5', '+ 6'), {'leaf', 'other'}),
                                   (source.replace('+ 5', '+ 6').replace('* 3', '* 4'), {'leaf'})):
                    entry.write_text(text)
                    extracted.clear()
                    result = session.compile(entry)
                    assert sorted(extracted) == ['leaf', 'other'], extracted
                    now = {item.name: item for item in result.snapshots}
                    assert {name for name in now if snapshots.get(name) is now[name]} == kept, now
                    snapshots = now
                    _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(entry)
                    assert not diagnostics
                    assert CBackend(result.ir).generate() == CBackend(lower(checker, stable_bindings=True)).generate()
                session.close()
            '''))
            result = subprocess.run(
                [sys.executable, '-I', '-S', str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'), str(script)],
                capture_output=True, text=True, timeout=90)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
