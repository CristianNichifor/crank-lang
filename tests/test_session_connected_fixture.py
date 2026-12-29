"""Connected aggregate/owner workload keeps compact scalar replay selective."""
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests' / 'fixtures' / 'session_connected' / 'main.crk'


class SessionConnectedFixtureTests(unittest.TestCase):
    def test_connected_generics_and_owners_replay_only_supported_scalar_body(self):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'client.py'
            script.write_text('from pathlib import Path\nroot = Path(__file__).parent\n'
                              + f'fixture = Path({str(FIXTURE)!r})\n' + textwrap.dedent(r'''
                from contextlib import ExitStack
                import copy
                import json
                from unittest.mock import patch
                from crank_lang.backends.c.backend import CBackend
                from tools.bench.benchmark_semantic_session import canonical_ir_sha256, compile_fresh_stable
                from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
                from crank_lang.backends.c.emitted_c import CEmissionSession
                from crank_lang.frontend.frontend import Checker, Node
                from crank_lang.ir.ir import Lowerer
                from crank_lang.frontend import generic_data
                from crank_lang.incremental import incremental_functions as reuse
                from crank_lang.ir import ir as ir_module

                path = root / 'main.crk'
                source = fixture.read_text()
                path.write_text(source)
                session = CEmissionSession(reuse_unchanged_bundle=False)

                def artifacts(backend):
                    c, manifest = backend.generate()
                    return (c, manifest, backend.native_header,
                            tuple(backend.native_modules.items()), backend.native_entry)

                def run():
                    seen = {key: [] for key in ('source', 'concrete', 'lower', 'thaw', 'copy', 'ir')}
                    roots = {}
                    block, lower = Checker.block, Lowerer.node
                    thaw, deepcopy, generate = reuse._thaw_lowered_body, copy.deepcopy, CBackend.generate
                    def observed_block(checker, body):
                        fn = checker.current
                        if fn is not None and fn.children is body:
                            phase = 'source' if checker._analysis_reuse is None else 'concrete'
                            seen[phase].append(fn.value)
                            if phase == 'source': roots[id(body)] = fn.value
                        return block(checker, body)
                    def observed_lower(lowerer, node, mapping):
                        if node.kind == 'fn':
                            seen['lower'].append(node.value)
                            roots[id(node.children)] = node.value
                        return lower(lowerer, node, mapping)
                    def observed_thaw(body, **kwargs):
                        fn = thaw(body, **kwargs)
                        seen['thaw'].append(None if fn is None else fn.value)
                        return fn
                    def observed_copy(value, *args, **kwargs):
                        if type(value) is Node and value.kind == 'fn':
                            seen['copy'].append(value.value)
                        elif id(value) in roots: seen['copy'].append(roots[id(value)])
                        return deepcopy(value, *args, **kwargs)
                    def observed_generate(backend):
                        seen['ir'].append(backend.ir)
                        return generate(backend)
                    with ExitStack() as stack:
                        for obj, name, hook in (
                            (Checker, 'block', observed_block), (Lowerer, 'node', observed_lower),
                            (reuse, '_thaw_lowered_body', observed_thaw),
                            (copy, 'deepcopy', observed_copy), (CBackend, 'generate', observed_generate),
                            (ir_module, 'clone_ast', observed_copy),
                            (generic_data, 'clone_ast', observed_copy),
                        ): stack.enter_context(patch.object(obj, name, hook))
                        result = session.emit(path)
                    ir, = seen.pop('ir')
                    fresh = compile_fresh_stable(path)
                    assert canonical_ir_sha256(ir) == canonical_ir_sha256(fresh)
                    expected = artifacts(CBackend(fresh))
                    assert (result.source, result.manifest, result.native_header,
                            tuple(result.native_modules.items()), result.native_entry) == expected
                    assert DirectWasmBackend(ir).generate() == DirectWasmBackend(fresh).generate()
                    return result, seen

                cold, first = run()
                warm, second = run()
                assert cold.body_hits == 0
                assert warm.body_hits > 0
                # The generic caller still checks its source, but reconstructs no
                # old AST and avoids concrete body checking and lowering.
                assert 'score' in second['source']
                for phase in ('concrete', 'lower', 'thaw'):
                    assert 'score' not in second[phase], (phase, second)
                # Unchanged owners are source-checked and lowered afresh; only
                # their concrete recheck is carried from the previous request.
                for name in ('owner', 'main'):
                    for phase in ('source', 'lower'):
                        assert name in second[phase], (name, phase, second)
                    assert name not in second['concrete'] and name not in second['thaw']
                assert any(name.startswith('identity__ct_') for name in second['concrete']), second
                # Owned nominal expansion transfers the source function directly.
                assert second['copy'].count('score') == 0, second
                assert first['copy'].count('score') == second['copy'].count('score')
                assert warm.source == cold.source

                # A source-supported scalar caller becoming unsupported must
                # return to fresh lowering, while preserving all artifacts.
                path.write_text(source.replace('return n + 1', 'return n / 1'))
                fallback, third = run()
                for phase in ('source', 'concrete', 'lower'):
                    assert 'score' in third[phase], (phase, third)
                assert 'score' not in third['thaw']
                path.write_text(source)
                recovered, fourth = run()
                again, fifth = run()
                for phase in ('concrete', 'lower', 'thaw'):
                    assert 'score' not in fifth[phase], (phase, fifth)
                assert again.source == recovered.source == cold.source
                report = {
                    'cold': {phase: values.count('score') for phase, values in first.items()},
                    'unchanged': {phase: values.count('score') for phase, values in second.items()},
                    'unsupported': {phase: values.count('score') for phase, values in third.items()},
                    'body_hits': {'cold': cold.body_hits, 'unchanged': warm.body_hits,
                                  'unsupported': fallback.body_hits},
                    'avoided_on_unchanged': {phase: first[phase].count('score') - second[phase].count('score')
                                             for phase in ('concrete', 'lower', 'copy')},
                }
                print(json.dumps(report, sort_keys=True))
                session.close()
            '''))
            result = subprocess.run(
                [sys.executable, '-I', '-S', str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'), str(script)],
                capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            print(result.stdout.strip())


if __name__ == '__main__':
    unittest.main()
