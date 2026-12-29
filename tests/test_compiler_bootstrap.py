"""The module compiler can run without constructing or importing legacy sessions."""
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]
INCREMENTAL = ROOT / "crank_lang/incremental"


class CompilerBootstrapTests(unittest.TestCase):
    def test_profile_helpers_preserve_driver_pins_and_receipt_bytes(self):
        from unittest.mock import patch
        from tools.bench import benchmark_scalability as scaling
        with tempfile.TemporaryDirectory() as folder:
            driver = Path(folder) / "probe.py"
            driver.write_bytes(b"first")
            with patch.object(scaling, "pins", side_effect=lambda: {"sources": {"tracked": "same"}}):
                before = scaling.driver_pins(driver)
                driver.write_bytes(b"second")
                after = scaling.driver_pins(driver)
            self.assertEqual(before["sources"], {"tracked": "same", "probe.py": scaling.sha256(b"first")})
            self.assertNotEqual(before, after)
            receipt = Path(folder) / "receipts/driver.json"
            scaling.write_json(receipt, {"z": 2, "a": 1}, sort_keys=True)
            self.assertEqual(receipt.read_text(), '{\n  "a": 1,\n  "z": 2\n}\n')
            scaling.write_json(receipt, {"z": 2, "a": 1})
            self.assertEqual(receipt.read_text(), '{\n  "z": 2,\n  "a": 1\n}\n')

    def test_edit_tools_do_not_require_the_session_driver(self):
        # The private-edit worker imports the evidence tools before it
        # selects a compiler tree. Avoid accidentally loading either tree.
        client = textwrap.dedent("""
            import sys
            sys.path.insert(0, sys.argv[1])
            sys.modules['tools.bench.benchmark_semantic_session'] = None
            from tools.bench import benchmark_private_edits, edit_support
            bundle = edit_support._emitted_bundle_sha256
            assert benchmark_private_edits._emitted_bundle_sha256 is bundle
            assert bundle('a', {}, '', {'a': '1', 'b': '2'}, '') != bundle(
                'a', {}, '', {'b': '2', 'a': '1'}, '')
            assert 'crank_lang' not in sys.modules

            from tools.profiling import profile_emitted_c_session, profile_semantic_session
            assert profile_semantic_session.canonical_ir_sha256 is edit_support.canonical_ir_sha256
            assert profile_emitted_c_session.compile_fresh_stable is edit_support.compile_fresh_stable
            for name in ('crank_lang.backends.c.emitted_c',
                         'crank_lang.incremental.incremental_functions',
                         'crank_lang.incremental.semantic_session'):
                assert name not in sys.modules, name
        """)
        result = subprocess.run([sys.executable, "-I", "-S", "-c", client, str(ROOT)],
                                cwd=ROOT, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_replay_guards_share_ownership_without_a_nested_semantic_cache(self):
        with tempfile.TemporaryDirectory() as folder:
            client = Path(folder) / "guard.py"
            client.write_text(textwrap.dedent("""
                import sys
                import threading
                import unittest
                from unittest.mock import patch
                from crank_lang.incremental.compiler_bootstrap import CompilerDrift, require_runtime
                from crank_lang.backends.c.emitted_c import CEmissionSession

                check = unittest.TestCase()
                runtime = require_runtime()
                if sys.argv[1] == "emission":
                    session = CEmissionSession(verify_executable_hash=True)
                    owner = session._functions
                    session.clear()
                    assert 'crank_lang.incremental.semantic_session' not in sys.modules
                    from crank_lang.incremental.semantic_session import SemanticSession
                    other = SemanticSession
                else:
                    from crank_lang.incremental.semantic_session import SemanticSession
                    with check.assertRaises(ValueError):
                        SemanticSession(max_entries=0)
                    owner = SemanticSession(verify_executable_hash=True)
                    other = CEmissionSession

                with check.assertRaisesRegex(RuntimeError, 'Only one'):
                    other()
                errors = []
                def validate():
                    try:
                        owner._validate()
                    except RuntimeError as error:
                        errors.append(str(error))
                worker = threading.Thread(target=validate)
                worker.start()
                worker.join()
                assert len(errors) == 1 and 'creating thread' in errors[0], errors
                with patch.object(runtime, 'validate', wraps=runtime.validate) as identity:
                    owner._validate()
                    identity.assert_called_once_with(_check_compiler=True, verify_executable_hash=True)
                with patch.object(runtime, 'validate', side_effect=CompilerDrift('changed')):
                    with check.assertRaisesRegex(CompilerDrift, 'changed'):
                        owner._validate()
                owner.clear()
                with check.assertRaisesRegex(CompilerDrift, 'closed'):
                    owner._validate()
                with check.assertRaisesRegex(RuntimeError, 'Only one'):
                    other()
            """))
            for mode in ("emission", "semantic"):
                with self.subTest(mode=mode):
                    result = subprocess.run(
                        [sys.executable, "-I", "-S", str(INCREMENTAL / "compiler_bootstrap.py"),
                         str(client), mode], cwd=ROOT, capture_output=True, text=True, timeout=30)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_both_launchers_share_runtime_without_loading_the_legacy_session(self):
        with tempfile.TemporaryDirectory() as folder:
            client = Path(folder) / "client.py"
            client.write_text(textwrap.dedent("""
                import sys
                from pathlib import Path
                from crank_lang.incremental import compiler_bootstrap
                from tools.bench.module_edit import ModuleEditSession

                assert sys.argv == [str(Path(__file__).resolve()), 'two words', '']
                runtime = compiler_bootstrap.require_runtime()
                files = dict(runtime.identity.sources)
                for launcher in ('compiler_bootstrap.py', 'semantic_session.py'):
                    assert 'crank_lang/incremental/' + launcher in files
                entry = Path(__file__).with_name('main.crk')
                entry.write_text('fn main() { print(1) }')
                session = ModuleEditSession()
                session.verify_ir(session.lower(entry))
                first = session.compile(entry)
                again = session.emit(entry)
                assert first.source == again.source
                assert session.stats == {"checked": 0, "reused": 1, "fallback": None}
                # Watch enters through the validating constructor, unlike the
                # benchmark worker that initializes a verified backend directly.
                from crank_lang.backends.c.backend import CBackend
                from crank_lang.incremental import module_c
                emission = module_c.Emission(session.published()[0], first.ir)
                backend = CBackend(first.ir, profile="hosted", _function_emission_reuse=emission.transaction)
                assert module_c.difference(again, emission.generate(backend)) is None
                session.close()
                runtime.validate()
                for module in ('tools.bench.benchmark_semantic_session',
                               'crank_lang.backends.c.emitted_c',
                               'crank_lang.incremental.incremental_functions',
                               'crank_lang.incremental.semantic_session'):
                    assert module not in sys.modules, module
                from crank_lang.backends.c import emitted_c, emission_fragments
                assert emitted_c.CEmission is emission_fragments.CEmission
                assert isinstance(again, emitted_c.CEmission)
                from crank_lang.incremental import semantic_session
                assert semantic_session.CompilerDrift is compiler_bootstrap.CompilerDrift
                assert compiler_bootstrap.require_runtime() is runtime
                runtime.validate()
            """))
            for name in ("compiler_bootstrap.py", "semantic_session.py"):
                with self.subTest(launcher=name):
                    result = subprocess.run(
                        [sys.executable, "-I", "-S", str(INCREMENTAL / name), str(client), "two words", ""],
                        cwd=ROOT, capture_output=True, text=True, timeout=90)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
