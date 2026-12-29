"""Exercise the lifetime of successive compiler results in one strict session."""
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]


class SessionRetentionTests(unittest.TestCase):
    def test_repeated_edits_keep_only_current_generations_and_roll_back_failures(self):
        client = textwrap.dedent('''
            from pathlib import Path
            import gc
            from unittest.mock import patch
            from weakref import ref

            from crank_lang.backends.c.backend import CBackend
            from tools.bench.benchmark_semantic_session import canonical_ir_sha256, compile_fresh_stable
            from crank_lang.backends.c.emitted_c import CEmissionSession
            from crank_lang.frontend.frontend import Fault
            from crank_lang.ir.immutable_ir import freeze_function

            path = Path(__file__).with_name('main.crk')
            session = CEmissionSession()

            def source_for(revision):
                # The first function and its source location stay identical.
                # Later edits change the second body, ABI, and symbol environment.
                ty = 'u32' if revision in (2, 3, 6) else 'i32'
                export = 'export ' if revision in (2, 3, 4, 6) else ''
                extra = 'fn extra()->i32 { return 7 }\\n' if revision % 2 else ''
                return ('fn stable(x:i32)->i32 { return x + 1 }\\n'
                        f'{export}fn edited(x:{ty})->{ty} {{ return x + {revision} }}\\n'
                        'fn main()->i32 { return stable(40) / 1 }\\n' + extra)

            def bundle(source, manifest, output):
                return (source, manifest, output.native_header,
                        tuple(output.native_modules.items()), output.native_entry)

            def check_fresh(output):
                ir = compile_fresh_stable(path)
                backend = CBackend(ir)
                source, manifest = backend.generate()
                assert bundle(output.source, output.manifest, output) == bundle(source, manifest, backend)
                if hasattr(output, 'ir'):
                    assert canonical_ir_sha256(output.ir) == canonical_ir_sha256(ir)

            def check_current(expected):
                # The division keeps main outside the compact replay grammar.
                identities = {entry.emission_identity for entry in session._functions._entries.values()}
                assert {identity.name for identity in identities} == expected
                assert len(session._functions._entries) == len(session._bodies) == len(expected)
                assert {identity for identity, _ in session._bodies} == identities

            def generations():
                return {entry.emission_identity.name: ref(entry.final)
                        for entry in session._functions._entries.values() if entry.final is not None}

            def fail_without_publication(request, error_type, message=None):
                entries, bodies, environment = (session._functions._entries, session._bodies,
                                                session._environment)
                previous_entries, previous_bodies = dict(entries), dict(bodies)
                try:
                    request(path)
                except error_type as error:
                    assert message is None or str(error) == message
                else:
                    raise AssertionError('failed edit was accepted')
                assert session._functions._entries is entries
                assert session._bodies is bodies
                assert session._environment is environment
                assert entries == previous_entries and bodies == previous_bodies

            path.write_text(source_for(0))
            held = session.compile(path)
            check_fresh(held)
            check_current({'stable', 'edited'})
            stable = generations()['stable']
            # Caller-owned mutations must not leak into later valid requests.
            held.ir.functions['stable'].attrs.clear()
            held.ir.binding_info.clear()
            held.manifest.clear()

            retired = []
            for revision in range(1, 8):
                previous = generations()
                current_source = source_for(revision)
                names = {'stable', 'edited'} | ({'extra'} if revision % 2 else set())
                if revision % 2:
                    path.write_text(current_source)
                    with patch.object(CBackend, 'helper_source',
                                      side_effect=RuntimeError('emission failed')):
                        fail_without_publication(session.compile, RuntimeError, 'emission failed')
                    if revision == 1:
                        path.write_text(source_for(0))
                        recovered = session.emit(path)
                        assert recovered.body_hits == 2
                        check_fresh(recovered)
                        path.write_text(current_source)
                    output = session.emit(path)
                    # The artifact-only request keeps old compatible payloads
                    # but must not capture a final image for either new body.
                    assert set(generations()) == {'stable'}
                else:
                    path.write_text(current_source.replace(f'return x + {revision}', 'return true'))
                    fail_without_publication(session.emit, Fault)
                    path.write_text(current_source)
                    output = session.compile(path)

                check_current(names)
                assert generations()['stable']() is stable()
                if revision in (1, 4, 7):
                    check_fresh(output)
                newly_retired = [generation for name, generation in previous.items() if name != 'stable']
                assert all(generation() is not None for generation in newly_retired)
                del held
                retired.extend(newly_retired)
                gc.collect()
                assert all(generation() is None for generation in retired), revision

                if revision % 2:
                    held = session.compile(path)
                    assert held.body_hits == len(names)
                    assert held.compilation.snapshot_hits == 1
                    assert held.compilation.snapshots_built == len(names) - 1
                    if revision == 7:
                        assert bundle(output.source, output.manifest, output) == bundle(
                            held.source, held.manifest, held)
                else:
                    held = output
                    warm = session.emit(path)
                    assert warm.body_hits == len(names)
                del output
                check_current(names)

            live = generations()
            expected = freeze_function(held.ir, 'edited')
            held.ir.functions['edited'].attrs.clear()
            session.close()
            check_current(set())
            assert all(generation() is not None for generation in live.values())
            snapshot = held.compilation.snapshot('edited')
            assert (snapshot.root, snapshot.binding_info, snapshot.summary_context, snapshot.graph) == (
                expected.root, expected.binding_info, expected.summary_context, expected.graph)
            del held
            gc.collect()
            assert all(generation() is None for generation in live.values())
        ''')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'client.py'
            path.write_text(client)
            result = subprocess.run(
                [sys.executable, '-I', '-S', str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'), str(path)],
                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
