from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "session_aggregates"


class SessionAggregateFixtureTests(unittest.TestCase):
    def test_session_matches_fresh_emission_across_aggregate_edits(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "client.py"
            fixture = repr(str(FIXTURE))
            script.write_text("from pathlib import Path\n"
                              "root = Path(__file__).parent\n"
                              f"fixture = Path({fixture})\n" + textwrap.dedent('''
                import shutil

                from crank_lang.backends.c.backend import CBackend
                from tools.bench.benchmark_semantic_session import canonical_ir_sha256
                from crank_lang.backends.c.emitted_c import CEmissionSession
                from crank_lang.frontend.frontend import Fault
                from crank_lang.ir.ir import lower
                from crank_lang.frontend.modules import ModuleLoader

                project = root / 'project'
                shutil.copytree(fixture, project)
                entry = project / 'main.crk'
                model = project / 'model.crk'
                scalar = project / 'scalar.crk'
                worker = project / 'worker.crk'

                def bundle(result):
                    return (canonical_ir_sha256(result.ir), result.source,
                            result.manifest, result.native_header,
                            tuple(result.native_modules.items()), result.native_entry)

                def fresh(path):
                    _, checker, diagnostics, _ = ModuleLoader(
                        stable_identities=True).load(path)
                    assert not diagnostics, diagnostics
                    ir = lower(checker, stable_bindings=True)
                    backend = CBackend(ir)
                    source, manifest = backend.generate()
                    return (canonical_ir_sha256(ir), source, manifest,
                            backend.native_header,
                            tuple(backend.native_modules.items()),
                            backend.native_entry)

                def scalar_generation():
                    matches = [key[0] for key in session._bodies
                               if key[0].name == 'scalar_adjust']
                    assert len(matches) == 1, matches
                    return matches[0]

                session = CEmissionSession()
                cold = session.compile(entry)
                assert bundle(cold) == fresh(entry)

                unchanged = session.compile(entry)
                assert bundle(unchanged) == fresh(entry)
                assert bundle(unchanged)[0] == bundle(cold)[0]
                assert unchanged.body_hits > 0
                scalar_generation_before_layout = scalar_generation()

                scalar_source = scalar.read_text()
                scalar.write_text(scalar_source.replace(
                    '    let copy = value\\n    return copy', '    return value'))
                leaf_edit = session.compile(entry)
                assert bundle(leaf_edit) == fresh(entry)
                assert bundle(leaf_edit)[0] != bundle(unchanged)[0]

                model_source = model.read_text()
                model.write_text(model_source.replace(
                    '    id: i32,\\n    weight: i32,\\n    state: State',
                    '    weight: i32,\\n    state: State,\\n    id: i32'))
                layout_edit = session.compile(entry)
                assert bundle(layout_edit) == fresh(entry)
                assert bundle(layout_edit)[0] != bundle(leaf_edit)[0]
                assert layout_edit.body_hits > 0
                assert scalar_generation() is scalar_generation_before_layout

                good_worker = worker.read_text()
                worker.write_text(good_worker.replace(
                    'weight: identity(i32, seed + 2)',
                    'weight: identity(i32, "invalid")'))

                def diagnostic_from_fresh():
                    def details(code, message, token):
                        return (code, message, token.file, token.start, token.end)
                    try:
                        _, checker, diagnostics, _ = ModuleLoader(
                            stable_identities=True).load(entry)
                        if diagnostics:
                            first = diagnostics[0]
                            return details(first.code, first.message, first.token)
                        lower(checker, stable_bindings=True)
                    except Fault as error:
                        diagnostic = error.diagnostic
                        return details(diagnostic.code, diagnostic.message,
                                       diagnostic.token)
                    raise AssertionError('invalid fixture unexpectedly compiled fresh')

                expected_diagnostic = diagnostic_from_fresh()
                try:
                    session.compile(entry)
                except Fault as error:
                    diagnostic = error.diagnostic
                    actual_diagnostic = (diagnostic.code, diagnostic.message,
                                         diagnostic.token.file,
                                         diagnostic.token.start,
                                         diagnostic.token.end)
                else:
                    raise AssertionError('invalid aggregate fixture was accepted')
                assert actual_diagnostic == expected_diagnostic

                worker.write_text(good_worker)
                recovered = session.compile(entry)
                assert bundle(recovered) == fresh(entry)
                session.close()
            '''))
            result = subprocess.run(
                [sys.executable, "-I", "-S", str(ROOT / "crank_lang/incremental/compiler_bootstrap.py"),
                 str(script)], capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
