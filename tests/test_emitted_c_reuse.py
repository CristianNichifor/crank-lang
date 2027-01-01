"""Producer-owned emitted C fragment reuse, without timing measurements."""
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]


class EmittedCReuseTests(unittest.TestCase):
    def client(self, body):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'client.py'
            script.write_text('from pathlib import Path\n'
                              'root = Path(__file__).parent\n' + textwrap.dedent(body))
            result = subprocess.run([sys.executable, '-I', '-S',
                                     str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'), str(script)],
                                    capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_scalability_generic_callers_reuse_c_and_preserve_helper_set(self):
        self.client('''
            from crank_lang.backends.c.emitted_c import CEmissionSession
            from tools.bench.benchmark_scalability import generate_workload, mutate
            from crank_lang.frontend.modules import ModuleLoader
            from crank_lang.ir.ir import lower
            from crank_lang.backends.c.backend import CBackend
            from tools.bench.edit_support import canonical_ir_sha256
            from pathlib import Path

            def emitted(result):
                return (canonical_ir_sha256(result.ir), result.source, result.manifest, result.native_header,
                        tuple(result.native_modules.items()), result.native_entry)

            def fresh(entry):
                _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(entry)
                assert not diagnostics
                ir = lower(checker, stable_bindings=True)
                backend = CBackend(ir)
                source, manifest = backend.generate()
                return (canonical_ir_sha256(ir), source, manifest, backend.native_header,
                        tuple(backend.native_modules.items()), backend.native_entry)

            workload = generate_workload(root, lines=120, modules=2)
            session = CEmissionSession()
            cold = session.compile(workload.source)
            assert cold.body_hits == 0
            assert cold.eligible_bodies_emitted >= 2
            assert emitted(cold) == fresh(workload.source)

            unchanged = session.compile(workload.source)
            assert unchanged.body_hits >= 2
            assert unchanged.eligible_bodies_emitted == 0
            assert emitted(unchanged) == fresh(workload.source)

            mutate(root, 'leaf-body')
            edited = session.compile(workload.source)
            assert edited.body_hits >= 1
            assert edited.eligible_bodies_emitted >= 1
            assert emitted(edited) == fresh(workload.source)

            # Mutating a returned compatibility IR cannot poison stored source
            # snapshots or cached C text.
            for fn in edited.ir.functions.values():
                if fn.value.startswith('m') and fn.attrs.get('source_declaration_id'):
                    fn.attrs['post_emission_poison'] = True
                    break
            recovered = session.compile(workload.source)
            assert recovered.body_hits >= 2
            assert emitted(recovered) == fresh(workload.source)
            # Insert an earlier specialization, leaving worker1's source intact.
            score = next(name for name in recovered.ir.functions if name.endswith('__score_1'))
            previous = recovered.compilation.snapshot(score)
            worker = root / 'bench' / 'worker0.crk'
            worker.write_text(worker.read_text().replace('export fn score_0',
                'fn extra(x:i64)->i64 { return identity(i64, x) }\\nexport fn score_0', 1))
            remapped = session.compile(workload.source)
            assert emitted(remapped) == fresh(workload.source)
            assert remapped.compilation.snapshot(score) is not previous
            generic = root / 'bench' / 'generic.crk'
            generic.write_text(generic.read_text().replace('return value', 'return value + value', 1))
            revised = session.compile(workload.source)
            assert emitted(revised) == fresh(workload.source)
            assert revised.compilation.snapshot(score) is not remapped.compilation.snapshot(score)
            session.close()
        ''')

    def test_returned_ir_and_outputs_cannot_poison_session(self):
        self.client('''
            from crank_lang.backends.c.emitted_c import CEmissionSession
            from crank_lang.frontend.modules import ModuleLoader
            from crank_lang.ir.ir import lower
            from crank_lang.backends.c.backend import CBackend
            from crank_lang.frontend.frontend import Node

            path = root / 'main.crk'
            path.write_text('fn leaf(x:i32)->i32 { return x+1 }\\n'
                            'fn other(x:i32)->i32 { return x+2 }\\n'
                            'fn main()->i32 { return leaf(1)+other(2) }')
            def fresh():
                _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(path)
                assert not diagnostics
                backend = CBackend(lower(checker, stable_bindings=True))
                source, manifest = backend.generate()
                return (source, manifest, backend.native_header,
                        tuple(backend.native_modules.items()), backend.native_entry)
            session = CEmissionSession()
            first = session.compile(path)
            expected = (first.source, dict(first.manifest), first.native_header,
                        tuple(first.native_modules.items()), first.native_entry)
            assert expected == fresh()
            leaf = first.ir.functions['leaf']
            pending = [leaf]
            while pending:
                node = pending.pop()
                if type(node) is not Node: continue
                if node.kind == 'literal':
                    node.value = 999
                    break
                pending.extend(child for child in node.children if type(child) is Node)
                for value in node.attrs.values():
                    if type(value) is Node: pending.append(value)
                    elif type(value) in (list, tuple): pending.extend(
                        child for child in value if type(child) is Node)
                    elif type(value) is dict: pending.extend(
                        child for child in value.values() if type(child) is Node)
            else: raise AssertionError('no mutable body literal found')
            first.manifest.clear()
            first.native_modules.clear()
            second = session.compile(path)
            actual = (second.source, second.manifest, second.native_header,
                      tuple(second.native_modules.items()), second.native_entry)
            assert second.body_hits >= 2
            fresh_bundle = fresh()
            assert fresh_bundle == expected
            assert actual == fresh_bundle
            session.clear()
            cold_again = session.compile(path)
            assert cold_again.body_hits == 0
            session.close()
            try: session.compile(path)
            except RuntimeError: pass
            else: raise AssertionError('closed emission session accepted work')
        ''')

    def test_artifact_emission_elides_final_images_and_matches_fresh_ir_and_bundle(self):
        self.client('''
            from crank_lang.incremental import query_graph
            from crank_lang.backends.c.backend import CBackend
            from tools.bench.benchmark_scalability import generate_workload, mutate
            from tools.bench.edit_support import canonical_ir_sha256, compile_fresh_stable
            from crank_lang.backends.c.emitted_c import CEmission, CEmissionSession
            from crank_lang.ir.immutable_ir import _ImageBuilder
            from unittest.mock import patch

            workload = generate_workload(root, lines=120, modules=2)
            session = CEmissionSession(reuse_unchanged_bundle=False)
            original_generate = CBackend.generate
            observed = []

            def observe(backend):
                observed.append(canonical_ir_sha256(backend.ir))
                return original_generate(backend)

            def emit(capture_shapes):
                ir = compile_fresh_stable(workload.source)
                expected_ir = canonical_ir_sha256(ir)
                backend = CBackend(ir)
                source, manifest = backend.generate()
                expected_summaries = [name for name in ir.functions
                                      if name.endswith(('__score_0', '__score_1'))]
                previous = session._functions._entries.graph
                summary_type = query_graph.FunctionDependencySummary
                with patch.object(CBackend, 'generate', observe), \\
                     patch.object(query_graph, 'FunctionDependencySummary',
                                  wraps=summary_type) as summaries, \\
                     patch.object(_ImageBuilder, 'capture', wraps=_ImageBuilder.capture) as captures:
                    result = session.emit(workload.source)
                    assert [len(call.args) for call in captures.call_args_list] == capture_shapes
                    constructed = [call.args[0] for call in summaries.call_args_list]
                    graph = session._functions._entries.graph
                    rebuilt = [name for name in expected_summaries
                               if previous is None or name not in previous.nodes
                               or name not in graph.nodes
                               or graph.nodes[name].summary is not previous.nodes[name].summary]
                    assert constructed == rebuilt, (constructed, rebuilt)
                    assert graph.stats.summaries_reused == len(expected_summaries) - len(rebuilt)
                assert observed.pop() == expected_ir
                assert type(result) is CEmission
                assert not hasattr(result, 'ir') and not hasattr(result, 'compilation')
                assert (result.source, result.manifest, result.native_header,
                        tuple(result.native_modules.items()), result.native_entry) == (
                    source, manifest, backend.native_header,
                    tuple(backend.native_modules.items()), backend.native_entry)
                return result

            cold = emit([1, 1])
            assert cold.body_hits == 0 and cold.eligible_bodies_emitted == 2
            cold.manifest['__run']['params'].append('poison')
            cold.native_modules.clear()
            cold.native_modules['poison'] = 'poison'
            warm = emit([])
            assert warm.body_hits == 2 and warm.eligible_bodies_emitted == 0

            previous_entries = session._functions._entries
            previous_bodies = session._bodies
            mutate(root, 'leaf-body')
            with patch.object(CBackend, 'helper_source', side_effect=RuntimeError('emission failed')):
                try:
                    session.emit(workload.source)
                except RuntimeError as error:
                    assert str(error) == 'emission failed'
                else:
                    raise AssertionError('injected emission failure ignored')
            assert session._functions._entries is previous_entries
            assert session._bodies is previous_bodies
            edited = emit([1])
            assert edited.body_hits == edited.eligible_bodies_emitted == 1
            assert edited.source != warm.source
            session.close()
        ''')

    def test_only_the_private_session_handoff_skips_a_second_ir_verification(self):
        self.client('''
            from crank_lang.backends.c.backend import CBackend
            from crank_lang.backends.c.emitted_c import CEmissionSession
            from crank_lang.frontend.frontend import Ty
            from crank_lang.incremental.incremental_functions import FunctionReuseSession
            from crank_lang.ir.ir_verify import IRInvariantError, verify_ir
            from unittest.mock import patch

            path = root / 'main.crk'
            path.write_text('fn main()->i32 { return 1 }')
            session = CEmissionSession()
            with patch('crank_lang.ir.ir_verify.verify_ir', wraps=verify_ir) as checked:
                compiled = session.compile(path)
                checked.assert_called_once()
                assert checked.call_args.args[0] is compiled.ir
                checked.reset_mock()
                emitted = session.emit(path, profile='freestanding')
                checked.assert_called_once()
                checked.reset_mock()
                with patch('crank_lang.backends.c.backend._build_emitted_native', return_value=((), 0)) as link:
                    session.build(path, root / 'out', native_artifact='exe')
                    backend = link.call_args.args[0]
                    transaction = backend._function_emission_reuse
                checked.assert_called_once()
                assert checked.call_args.args[0] is backend.ir
                checked.reset_mock()

                public = CBackend(compiled.ir, profile='freestanding')
                checked.assert_called_once()
                assert public.generate() == (emitted.source, emitted.manifest)
                compiled.ir.functions['main'].attrs['return'] = Ty('Type')
                checked.reset_mock()
                try:
                    CBackend(compiled.ir, _function_emission_reuse=transaction)
                except IRInvariantError:
                    pass
                else:
                    raise AssertionError('a C reuse transaction bypassed verification')
                checked.assert_called_once()

            class OtherProducer(FunctionReuseSession):
                def _stage(self, *args, **kwargs):
                    raise AssertionError('subclass was permitted to stage IR')

            with patch.object(session, '_functions', object.__new__(OtherProducer)):
                try:
                    session.emit(path)
                except TypeError:
                    pass
                else:
                    raise AssertionError('subclass was accepted as an owned producer')
            session.close()
        ''')

    def test_private_backend_skips_resource_scans_only_for_arena_free_ir(self):
        self.client('''
            from crank_lang.backends.c import backend
            from tools.bench.edit_support import compile_fresh_stable
            from crank_lang.backends.c.emitted_c import CEmissionSession
            from unittest.mock import patch

            path = root / 'main.crk'
            from crank_lang.frontend.modules import ModuleLoader
            session = CEmissionSession(reuse_unchanged_bundle=False)
            pure = 'fn main()->i32 { return 1 }'
            head = 'import "base:mem"\\nerror Error { include mem.ArenaError }\\n'
            arena = head + 'fn main()->Error!void { mut heap = system_allocator() mut a=try arena(mut heap, 64) return }'
            parameter = 'fn accepts(a:mut Allocator) {} ' + pure  # nothing calls it
            system = 'fn main()->i32 { mut a=system_allocator() return 1 }'  # calls the heap directly
            authority = arena.replace('return }', 'accepts(mut a) return }') + ' fn accepts(a:mut Allocator) {}'
            fixed = (head + 'fn main()->Error!void { mut raw=[8]u8{0,0,0,0,0,0,0,0} '
                     'mut a=try arena_from_slice(mut raw) return }')
            provider = 'extern "C" allocator pool; ' + pure
            flag_names = ('arena_enabled', 'authority_enabled', 'region_enabled',
                          'provider_enabled', 'region_only')
            no_features = (False,) * len(flag_names)
            cases = [
                (pure, 'hosted', no_features),
                (pure, 'hosted', no_features),
                (arena, 'hosted', (True, False, False, False, False)),
                (parameter, 'hosted', no_features),
                (system, 'hosted', no_features),
                (authority, 'hosted', (True, True, False, False, False)),
                (parameter, 'freestanding', no_features),
                (fixed, 'hosted', (True, False, True, False, False)),
                (fixed, 'freestanding', (True, False, True, False, True)),
                (provider, 'hosted', (True, False, False, True, False)),
            ]
            generate = backend.CBackend.generate
            observed = []

            def observe(emitter):
                observed.append(tuple(getattr(emitter, name) for name in flag_names))
                return generate(emitter)

            def bundle(source, manifest, output):
                return (source, manifest, output.native_header,
                        tuple(output.native_modules.items()), output.native_entry)

            for source, profile, expected_flags in cases:
                path.write_text(source)
                fresh_ir = compile_fresh_stable(path)
                with patch.object(backend._Survey, 'uses_arena', autospec=True,
                                  side_effect=backend._Survey.uses_arena) as broad, \\
                     patch.object(backend, 'uses_regions_and_authority',
                                  wraps=backend.uses_regions_and_authority) as narrow:
                    with patch.object(backend.CBackend, 'generate', observe):
                        emitted = session.emit(path, profile=profile)
                    assert observed.pop() == expected_flags, (source, profile)
                    broad.assert_called_once()
                    if profile == 'freestanding' and source == parameter:
                        assert tuple(broad.call_args.args[1].functions) == ('main',)
                    assert narrow.call_count == int(expected_flags[0])
                    narrow.reset_mock()
                    _, checker, diagnostics, _ = ModuleLoader().load(path)
                    assert not diagnostics, diagnostics
                    owned = backend.CBackend(checker, profile=profile, _owned_lowering=True)
                    assert narrow.call_count == int(expected_flags[0])
                    assert tuple(getattr(owned, name) for name in flag_names) == expected_flags
                    narrow.reset_mock()
                    # Passing a flag cannot confer ownership of already-lowered IR.
                    public = backend.CBackend(fresh_ir, profile=profile, _owned_lowering=True)
                    narrow.assert_called_once()
                assert tuple(getattr(public, name) for name in flag_names) == expected_flags
                c, manifest = public.generate()
                assert bundle(c, manifest, public) == bundle(emitted.source, emitted.manifest, emitted)
            session.close()
        ''')

    def test_malformed_replayed_ir_fails_lowerer_verification_before_emission(self):
        self.client('''
            from crank_lang.backends.c.backend import CBackend
            from crank_lang.backends.c.emitted_c import CEmissionSession
            from crank_lang.frontend.frontend import Ty
            from crank_lang.ir.ir_verify import IRInvariantError, verify_ir
            from unittest.mock import patch
            from crank_lang.incremental import incremental_functions

            path = root / 'main.crk'
            # The nominal namespace forces ordinary lowered replay, whose
            # graph must still pass whole-program verification before emission.
            path.write_text('type Record { value:i32 } fn main()->i32 { return 1 }')
            session = CEmissionSession(reuse_unchanged_bundle=False)
            session.emit(path)
            previous_entries = session._functions._entries
            previous_bodies = session._bodies
            thaw = incremental_functions._thaw_lowered_body

            def malformed(image):
                function = thaw(image)
                function.children[0].children[0].attrs['resolved'] = Ty('Type')
                return function

            with patch.object(incremental_functions, '_thaw_lowered_body', malformed), \\
                 patch('crank_lang.ir.ir_verify.verify_ir', wraps=verify_ir) as checked, \\
                 patch.object(CBackend, 'generate') as generate:
                try:
                    session.emit(path)
                except IRInvariantError as error:
                    assert 'unlowered compile-time type' in error.diagnostic.message
                else:
                    raise AssertionError('malformed replay reached emission')
                checked.assert_called_once()
                generate.assert_not_called()
            assert session._functions._entries is previous_entries
            assert session._bodies is previous_bodies
            assert session.emit(path).body_hits == 1
            session.close()
        ''')

    def test_snapshot_inspection_after_ir_mutation_and_generation_release(self):
        self.client('''
            from unittest.mock import patch
            import gc
            from weakref import ref
            from crank_lang.backends.c.emitted_c import CEmissionSession
            from crank_lang.ir.immutable_ir import freeze_function, FunctionSnapshot, _CheckedGeneration
            from crank_lang.incremental.incremental_functions import FunctionCompilation
            path = root / 'main.crk'
            source = 'fn leaf(x:i32)->i32 { let n = x + 1 return n }'
            path.write_text(source)
            session = CEmissionSession()
            with patch('crank_lang.incremental.incremental_functions._freeze_functions_verified',
                       side_effect=AssertionError('eager checked snapshots')), \\
                 patch.object(_CheckedGeneration, 'snapshot',
                              side_effect=AssertionError('eager image expansion')):
                cold = session.compile(path)
                warm = session.compile(path)
                assert warm.body_hits == 1
                expected = freeze_function(cold.ir, 'leaf')
            old = ref(next(iter(session._functions._entries.values())).final)
            cold.ir.functions['leaf'].attrs.clear()
            cold.ir.binding_info.clear()
            assert type(cold.compilation) is FunctionCompilation
            snapshot = cold.compilation.snapshot('leaf')
            assert type(snapshot) is FunctionSnapshot
            assert snapshot.graph == expected.graph
            assert (snapshot.root, snapshot.binding_info, snapshot.summary_context) == (
                expected.root, expected.binding_info, expected.summary_context)
            assert warm.compilation.snapshots == (snapshot,)
            path.write_text(source.replace('x + 1', 'x + 2'))
            edited = session.compile(path)
            gc.collect()
            assert old() is None
            assert edited.compilation.snapshot('leaf') is not snapshot
            current = ref(next(iter(session._functions._entries.values())).final)
            session.clear()
            gc.collect()
            assert current() is None and not session._bodies and not session._functions._entries
            again = session.compile(path)
            assert again.body_hits == 0
            # A caller-held result remains inspectable after the producer closes.
            session.close()
            assert again.compilation.snapshot('leaf').graph == edited.compilation.snapshot('leaf').graph
        ''')

    def test_failed_check_and_drift_do_not_publish_generations(self):
        self.client('''
            from unittest.mock import patch
            from crank_lang.backends.c.emitted_c import CEmissionSession
            from crank_lang.incremental.semantic_dependencies import DependencyChanged
            from crank_lang.incremental.semantic_session import CompilerDrift
            from crank_lang.frontend.frontend import Fault
            from crank_lang.incremental import query_graph
            path = root / 'main.crk'
            original = 'fn leaf(x:i32)->i32 { return x+1 }'
            path.write_text(original)
            session = CEmissionSession()
            cold = session.compile(path)
            previous = session._functions._entries
            fragments = session._bodies
            path.write_text(original.replace('x+1', 'true'))
            try: session.compile(path)
            except Fault: pass
            else: raise AssertionError('invalid function accepted')
            assert session._functions._entries is previous and session._bodies is fragments
            path.write_text(original)
            extract = query_graph.query_function_dependencies
            def change_source(ir, **options):
                path.write_text(original.replace('x+1', 'x+2'))
                return extract(ir, **options)
            with patch.object(query_graph, 'query_function_dependencies', change_source):
                try: session.compile(path)
                except DependencyChanged: pass
                else: raise AssertionError('source drift accepted')
            assert session._functions._entries is previous and session._bodies is fragments
            path.write_text(original)
            recovered = session.compile(path)
            assert recovered.compilation.snapshot('leaf') is cold.compilation.snapshot('leaf')
            session._functions._guard.close()
            try: session.compile(path)
            except CompilerDrift: pass
            else: raise AssertionError('invalidated runtime accepted')
            assert not session._functions._entries and not session._bodies
        ''')

    def test_strict_unchanged_emit_hashes_executable_only_at_request_boundaries(self):
        self.client('''
            from crank_lang.backends.c.emitted_c import CEmissionSession
            from unittest.mock import patch
            from crank_lang.incremental import semantic_dependencies

            source = root / 'main.crk'
            source.write_text('fn main()->i32 { return 1 }')
            session = CEmissionSession(verify_executable_hash=True, reuse_unchanged_bundle=False)
            cold = session.emit(source)
            with patch.object(semantic_dependencies, 'file_digest',
                              wraps=semantic_dependencies.file_digest) as digest:
                warm = session.emit(source)
            assert digest.call_count == 2, digest.call_count
            assert warm.body_hits > 0 and warm.eligible_bodies_emitted == 0
            assert (warm.source, warm.manifest) == (cold.source, cold.manifest)
            session.close()
        ''')

    def test_request_boundaries_check_identity_and_reuse_executable_digest(self):
        self.client('''
            from crank_lang.backends.c.emitted_c import CEmissionSession
            from unittest.mock import patch
            import os
            from crank_lang.incremental import semantic_dependencies

            os.environ.pop(semantic_dependencies.STRICT_REHASH_ENV, None)
            source = root / 'main.crk'
            source.write_text('fn main()->i32 { return 1 }')
            session = CEmissionSession(reuse_unchanged_bundle=False)
            cold = session.emit(source)

            def request(call, stat=os.stat, fstat=os.fstat):
                with patch.object(semantic_dependencies, 'file_digest',
                                  wraps=semantic_dependencies.file_digest) as digest, \
                     patch.object(semantic_dependencies, '_compiler_identity',
                                  wraps=semantic_dependencies._compiler_identity) as identity, \
                     patch.object(semantic_dependencies.os, 'stat', stat), \
                     patch.object(semantic_dependencies.os, 'fstat', fstat):
                    return call(source), identity.call_count, digest.call_count

            # Entry and pre-publication checks still run; unchanged executable
            # metadata reuses the digest instead of rehashing the interpreter.
            warm, checks, hashes = request(session.emit)
            assert (checks, hashes) == (2, 0), (checks, hashes)
            assert warm.body_hits > 0 and warm.eligible_bodies_emitted == 0
            assert (warm.source, warm.manifest) == (cold.source, cold.manifest)
            # Inspecting compilation drops only the check adjacent to another.
            assert request(session.compile)[1:] == (3, 0)

            class retouched:
                def __init__(self, status):
                    self.status = status
                    self.st_ctime_ns = status.st_ctime_ns + 1
                def __getattr__(self, name):
                    return getattr(self.status, name)
            real_stat, real_fstat = os.stat, os.fstat
            changed, checks, hashes = request(
                session.emit, lambda *a, **k: retouched(real_stat(*a, **k)),
                lambda *a: retouched(real_fstat(*a)))
            assert (checks, hashes) == (2, 1), (checks, hashes)
            assert changed.source == cold.source
            session.close()
        ''')

    def test_drift_during_successful_emission_never_publishes_replacement(self):
        for drift in ('compiler', 'runtime'):
            with self.subTest(drift=drift):
                self.client('drift = ' + repr(drift) + '\n' + textwrap.dedent('''
                    from crank_lang.backends.c.backend import CBackend
                    from dataclasses import replace
                    from crank_lang.backends.c.emitted_c import CEmissionSession
                    from crank_lang.incremental.semantic_session import CompilerDrift
                    from unittest.mock import patch
                    from crank_lang.incremental import semantic_dependencies
                    import sys

                    source = root / 'main.crk'
                    source.write_text('fn main()->i32 { return 1 }')
                    session = CEmissionSession(verify_executable_hash=True)
                    successful = session.emit(source)
                    previous = session._functions._entries
                    fragments = session._bodies
                    source.write_text('fn main()->i32 { return 2 }')
                    generate = CBackend.generate
                    identity = semantic_dependencies._compiler_identity
                    changed = False
                    backend_module = sys.modules['crank_lang.backends.c.backend']

                    def observe_identity(**options):
                        assert options['verify_executable_hash'] is True
                        assert options['source_pins'] is sys.meta_path[0]._source_pins
                        observed = identity(**options)
                        return (replace(observed, executable_sha256='changed')
                                if changed and drift == 'compiler' else observed)

                    def generate_then_drift(backend):
                        global changed
                        result = generate(backend)
                        changed = True
                        if drift == 'runtime':
                            sys.modules['crank_lang.backends.c.backend'] = object()
                        return result

                    try:
                        with patch.object(CBackend, 'generate', generate_then_drift), \\
                             patch.object(semantic_dependencies, '_compiler_identity', observe_identity), \\
                             patch.object(session, '_commit_emission',
                                          wraps=session._commit_emission) as publish:
                            try:
                                session.emit(source)
                            except CompilerDrift:
                                pass
                            else:
                                raise AssertionError('mid-request drift accepted')
                            publish.assert_not_called()
                    finally:
                        sys.modules['crank_lang.backends.c.backend'] = backend_module
                    # Invalidation clears the last successful generation in place;
                    # no replacement generation may become observable.
                    assert session._functions._entries is previous and not previous
                    assert session._bodies is fragments and not fragments
                    assert session._environment is None
                    assert 'return 1' in successful.source
                    try:
                        session.emit(source)
                    except CompilerDrift:
                        pass
                    else:
                        raise AssertionError('invalidated session reopened')
                '''))

    def test_foreign_and_provider_sources_disable_generations(self):
        self.client('''
            from crank_lang.backends.c.emitted_c import CEmissionSession
            from crank_lang.backends.c.backend import CBackend
            path = root / 'main.crk'
            source = 'fn leaf(x:i32)->i32 { return x+1 }'
            session = CEmissionSession()
            for declaration in ('extern "C" fn external(x:i32)->i32;',
                                'extern "C" allocator foreign_pool;'):
                path.write_text(source)
                assert session.compile(path).eligible_bodies_emitted == 1
                path.write_text(source + '\\n' + declaration)
                external = session.compile(path)
                assert external.body_hits == external.eligible_bodies_emitted == 0
                assert external.compilation.snapshots == ()
                assert not session._bodies and not session._functions._entries
                assert CBackend(external.ir).generate() == (external.source, external.manifest)
            session.close()
        ''')

    def test_artifact_emission_failure_with_runtime_drift_closes_both_caches(self):
        self.client('''
            from crank_lang.backends.c.backend import CBackend
            from crank_lang.backends.c.emitted_c import CEmissionSession
            from crank_lang.incremental.semantic_session import CompilerDrift
            from unittest.mock import patch

            source = root / 'main.crk'
            source.write_text('fn main()->i32 { return 1 }')
            session = CEmissionSession(reuse_unchanged_bundle=False)
            session.emit(source)
            assert session._functions._entries and session._bodies

            def fail_after_drift(backend):
                session._functions._guard.close()
                raise RuntimeError('emission failed')

            with patch.object(CBackend, 'generate', fail_after_drift):
                try:
                    session.emit(source)
                except CompilerDrift:
                    pass
                else:
                    raise AssertionError('compiler drift during emission failure ignored')
            assert not session._functions._entries and not session._bodies
            assert session._environment is None
        ''')

    def test_cached_body_keeps_its_complete_helper_requirements(self):
        self.client('''
            from crank_lang.backends.c.emitted_c import CEmissionSession
            from crank_lang.frontend.modules import ModuleLoader
            from crank_lang.ir.ir import lower
            from crank_lang.backends.c.backend import CBackend
            path = root / 'main.crk'
            source = ('fn early(x:i32)->i32 { return x+1 }\\n'
                      'fn late(x:i32)->i32 { return x+2 }\\n'
                      'fn main()->i32 { return early(1)+late(2) }')
            path.write_text(source)
            def fresh():
                _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(path)
                assert not diagnostics
                backend = CBackend(lower(checker, stable_bindings=True))
                c, manifest = backend.generate()
                return (c, manifest, backend.native_header,
                        tuple(backend.native_modules.items()), backend.native_entry)
            session = CEmissionSession()
            first = session.compile(path)
            assert first.eligible_bodies_emitted >= 2
            path.write_text(source.replace('return x+1 }', 'return 0   }'))
            second = session.compile(path)
            assert second.body_hits == 1
            assert second.eligible_bodies_emitted >= 1
            bundle = (second.source, second.manifest, second.native_header,
                      tuple(second.native_modules.items()), second.native_entry)
            assert bundle == fresh()
            assert 'uni_checked_i32_add' in second.source
            session.close()
        ''')

    def test_emission_failure_does_not_publish_staged_fragments(self):
        self.client('''
            from crank_lang.backends.c.emitted_c import CEmissionSession
            from crank_lang.backends.c.backend import CBackend
            from unittest.mock import patch
            path = root / 'main.crk'
            original = ('fn left(x:i32)->i32 { return x+1 }\\n'
                        'fn right(x:i32)->i32 { return x+2 }\\n'
                        'fn main()->i32 { return left(1)+right(2) }')
            path.write_text(original)
            session = CEmissionSession()
            first = session.compile(path)
            previous = dict(session._bodies)
            entries = session._functions._entries
            path.write_text(original.replace('return x+1', 'return x+9'))
            with patch.object(CBackend, 'helper_source', side_effect=RuntimeError('injected')):
                try: session.compile(path)
                except RuntimeError as error: assert str(error) == 'injected'
                else: raise AssertionError('injected emission failure was ignored')
            assert session._bodies == previous and session._functions._entries is entries
            recovered = session.compile(path)
            _, checker, diagnostics, _ = __import__('crank_lang.frontend.modules', fromlist=['*']).ModuleLoader(
                stable_identities=True).load(path)
            assert not diagnostics
            backend = CBackend(__import__('crank_lang.ir.ir', fromlist=['*']).lower(checker, stable_bindings=True))
            source, manifest = backend.generate()
            assert (recovered.source, recovered.manifest, recovered.native_header,
                    tuple(recovered.native_modules.items()), recovered.native_entry) == (
                    source, manifest, backend.native_header,
                    tuple(backend.native_modules.items()), backend.native_entry)
            assert recovered.body_hits >= 1
            session.close()
        ''')

    def test_symbol_environment_and_signature_changes_force_safe_misses(self):
        self.client('''
            from crank_lang.backends.c.emitted_c import CEmissionSession
            from crank_lang.frontend.modules import ModuleLoader
            from crank_lang.ir.ir import lower
            from crank_lang.backends.c.backend import CBackend
            path = root / 'main.crk'
            source = ('fn leaf(x:i32)->i32 { return x+1 }\\n'
                      'fn mode(x:i32)->i32 { return x+2 }\\n'
                      'fn main()->i32 { return leaf(1)+mode(2) }')
            path.write_text(source)
            def fresh():
                _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(path)
                assert not diagnostics
                backend = CBackend(lower(checker, stable_bindings=True))
                c, manifest = backend.generate()
                return (c, manifest, backend.native_header,
                        tuple(backend.native_modules.items()), backend.native_entry)
            def bundle(result):
                return (result.source, result.manifest, result.native_header,
                        tuple(result.native_modules.items()), result.native_entry)
            session = CEmissionSession()
            assert session.compile(path).body_hits == 0
            path.write_text(source.replace('fn mode(', 'export extern "C" fn mode('))
            exported = session.compile(path)
            assert exported.body_hits == 0  # the first C export brings the runtime for threads
            assert bundle(exported) == fresh()
            exported_source = path.read_text().replace(
                'leaf(x:i32)', 'leaf(y:i32)').replace('return x+1', 'return y+1')
            path.write_text(exported_source)
            signature_changed = session.compile(path)
            assert bundle(signature_changed) == fresh()
            assert signature_changed.body_hits == 1
            # Appending a declaration leaves existing source locations intact,
            # but changes the complete function-symbol environment.
            path.write_text(exported_source + '\\nfn extra(x:i32)->i32 { return x }\\n')
            renumbered = session.compile(path)
            assert renumbered.body_hits == 0
            assert bundle(renumbered) == fresh()
            session.close()
        ''')


if __name__ == '__main__':
    unittest.main()
