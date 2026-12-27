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
                for module in ('crank_lang.backends.c.emitted_c',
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
