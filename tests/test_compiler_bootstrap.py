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
                session.close()
                runtime.validate()
                assert 'crank_lang.incremental.semantic_session' not in sys.modules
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
