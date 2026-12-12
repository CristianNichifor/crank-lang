"""Whole-program reuse contracts run through the source-only bootstrap."""
import os
from pathlib import Path
import py_compile
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]


class SemanticSessionTests(unittest.TestCase):
    def test_compiler_application_dependency_edit_and_failure_match_fresh(self):
        workload = self.root / 'workload'
        shutil.copytree(ROOT / 'examples/compiler-workload', workload)
        self.client('''
            from crank_lang.backends.c.backend import CBackend
            from tools.bench.benchmark_semantic_session import canonical_ir_sha256
            from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
            from crank_lang.frontend.frontend import Fault
            from crank_lang.ir.ir import lower
            from crank_lang.frontend.modules import compile_path
            path = root / 'workload/main.crk'
            dependency = root / 'workload/lexer.crk'
            session = SemanticSession(max_entries=4)
            def bundle(ir):
                fingerprint = canonical_ir_sha256(ir)
                c = CBackend(ir)
                generated, manifest = c.generate()
                return (fingerprint, generated, manifest, c.native_header,
                        tuple(c.native_modules.items()), c.native_entry,
                        DirectWasmBackend(ir).generate())
            def verify():
                _, checker, diagnostics, _ = compile_path(path)
                assert not diagnostics
                assert bundle(session.compile(path)) == bundle(lower(checker))
            verify()
            verify()
            original = dependency.read_text()
            dependency.write_text(original + '\\n// dependency revision\\n')
            verify()
            assert (session.hits, session.misses, session.size) == (1, 2, 1)
            dependency.write_text(original + '\\nfn broken(\\n')
            before = (session.hits, session.misses, session.size)
            try: session.compile(path)
            except Fault: pass
            else: raise AssertionError('invalid dependency accepted')
            assert (session.hits, session.misses, session.size) == before
            dependency.write_text(original + '\\n// dependency revision\\n')
            verify()
            assert session.hits == 2
        ''')

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def client(self, body, compiler=ROOT):
        script = self.root / 'client.py'
        script.write_text('from pathlib import Path\nfrom crank_lang.incremental.semantic_session import SemanticSession, CompilerDrift\n'
                          'root = Path(__file__).parent\n' + textwrap.dedent(body))
        result = subprocess.run([sys.executable, '-I', '-S', str(compiler / 'crank_lang/incremental/semantic_session.py'), str(script)],
                                capture_output=True, text=True, timeout=90)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def compiler_copy(self):
        compiler = self.root / 'compiler'
        shutil.copytree(ROOT / 'crank_lang', compiler / 'crank_lang', ignore=shutil.ignore_patterns('__pycache__'))
        for folder in ('base', 'core', 'runtime'):
            (compiler / folder).symlink_to(ROOT / folder)
        return compiler

    def test_hit_skips_all_semantic_passes_and_preserves_owned_graph(self):
        self.client('''
            from crank_lang.tooling.compiler_profile import CompilerProfiler
            from crank_lang.frontend.modules import compile_path
            from crank_lang.ir.ir import lower
            path = root / 'main.crk'
            path.write_text('type Box(comptime T:Type){value:T}\\n'
                            'fn get(comptime T:Type,b:Box(T))->T{return b.value}\\n'
                            'fn main()->i32{return get(i32,Box(i32){value:7})}')
            session = SemanticSession()
            with CompilerProfiler() as cold:
                first = session.compile(path)
            phases = {event['phase'] for event in cold.events}
            assert {'checking', 'specialization checking', 'ownership', 'origins', 'IR verification'} <= phases
            assert {'semantic session snapshot copy', 'semantic session miss checking/lowering',
                    'semantic session publication', 'semantic session dependency key'} <= phases
            expected = lower(compile_path(path)[1]).dump()
            assert first.dump() == expected
            name = next(iter(first.functions))
            first.functions[name].attrs['poison'] = []
            first.source_inputs.clear()
            first.analysis_stats.clear()
            first.binding_info.clear()
            first.program.attrs['poison'] = True
            with CompilerProfiler() as warm:
                second = session.compile(path)
            assert second.dump() == expected
            assert 'resolution' not in {event['phase'] for event in warm.events}
            assert 'semantic session manifest verification' in {event['phase'] for event in warm.events}
            assert 'semantic session hit return copy' in {event['phase'] for event in warm.events}
            assert not ({'checking', 'specialization checking', 'ownership', 'origins', 'IR verification'} &
                        {event['phase'] for event in warm.events})
            assert second.source_inputs and second.binding_info
            assert 'poison' not in second.program.attrs
            assert next(n for n in second.program.children if n.kind == 'fn' and n.value == name) is second.functions[name]
            assert (session.hits, session.misses, session.size) == (1, 1, 1)
        ''')

    def test_miss_takes_one_private_snapshot_and_hit_takes_one_return_copy(self):
        self.client('''
            from unittest.mock import patch
            from crank_lang.incremental.semantic_session import _Snapshot
            path = root / 'main.crk'; path.write_text('fn main()->i32{return 7}')
            session = SemanticSession(max_entries=1)
            init, thaw = _Snapshot.__init__, _Snapshot.thaw
            frozen, thawed = [], []
            def count_init(self, value, shared):
                frozen.append(value)
                init(self, value, shared)
            def count_thaw(self):
                thawed.append(self)
                return thaw(self)
            with patch.object(_Snapshot, '__init__', count_init):
                with patch.object(_Snapshot, 'thaw', count_thaw):
                    first = session.compile(path)
                    assert len(frozen) == 1, ('miss snapshots', len(frozen))
                    assert frozen[0] is first, 'Miss must return the original lowered graph'
                    snapshot = next(iter(session._entries.values()))
                    assert type(snapshot.data) is bytes and snapshot.tree is None
                    assert thawed == [snapshot], 'Miss proves its snapshot loads once'
                    second = session.compile(path)
                    assert len(frozen) == 1 and thawed == [snapshot, snapshot]
            assert first is not second and first.dump() == second.dump()
            assert (session.hits, session.misses, session.size) == (1, 1, 1)
        ''')

    def test_original_miss_and_each_hit_own_disjoint_mutable_graphs(self):
        self.client('''
            from crank_lang.semantics.affine import Affine
            from crank_lang.frontend.frontend import Ty
            from tools.bench.benchmark_semantic_session import canonical_ir_sha256
            path = root / 'main.crk'
            path.write_text('type Pair {left:i32,right:i32} '
                            'fn main()->i32 {let pair=Pair{left:7,right:9} return pair.left+pair.right}')
            session = SemanticSession(max_entries=1)
            first = session.compile(path)
            entry = next(iter(session._entries.values()))
            frozen = entry.data
            assert type(frozen) is bytes and entry.tree is None
            snapshot = entry.thaw()
            def mutable_ids(value, seen=None):
                if seen is None: seen = set()
                if isinstance(value, (Ty, Affine)) or value is None or type(value) in (str,int,float,bool,bytes):
                    return set()
                identity = id(value)
                if identity in seen: return set()
                seen.add(identity)
                if type(value) is dict:
                    children = [child for pair in value.items() for child in pair]
                    result = {identity}
                elif type(value) in (list,set,tuple,frozenset):
                    children = value
                    result = {identity} if type(value) in (list,set) else set()
                else:
                    children = [vars(value)]
                    result = {identity}
                for child in children: result.update(mutable_ids(child,seen))
                return result
            def aliases(ir):
                assert ir.functions['main'] is next(n for n in ir.program.children
                    if n.kind == 'fn' and n.value == 'main')
            aliases(first); aliases(snapshot)
            expected = canonical_ir_sha256(first)
            assert canonical_ir_sha256(snapshot) == expected
            assert mutable_ids(first).isdisjoint(mutable_ids(snapshot))
            # Poison every major mutable category reachable from the original
            # miss result, including nested attributes and diagnostic tokens.
            first.functions['main'].attrs['caller_poison'] = {'values':[1]}
            first.functions['main'].token.line = 999
            first.functions['main'].children.clear()
            first.program.attrs['caller_poison'] = True
            record = next(iter(first.records.values()))
            record.attrs['caller_poison'] = ['record']
            record.token.file = 'caller-mutated.crk'
            first.binding_info.clear(); first.source_inputs.clear(); first.analysis_stats.clear()
            assert canonical_ir_sha256(snapshot) == expected
            second = session.compile(path)
            aliases(second)
            assert canonical_ir_sha256(second) == expected
            assert mutable_ids(second).isdisjoint(mutable_ids(first) | mutable_ids(snapshot))
            second.program.children.clear()
            second.records.clear()
            third = session.compile(path)
            aliases(third)
            assert canonical_ir_sha256(third) == expected
            assert mutable_ids(third).isdisjoint(mutable_ids(second) | mutable_ids(snapshot))
            assert next(iter(session._entries.values())) is entry and entry.data is frozen
            assert (session.hits, session.misses, session.size) == (2,1,1)
        ''')

    def test_failed_miss_copy_or_edited_compile_keeps_prior_entry_at_capacity_one(self):
        self.client('''
            from unittest.mock import patch
            from crank_lang.frontend.frontend import Fault
            from crank_lang.ir.ir import ProgramIR
            from crank_lang.incremental.semantic_session import _Snapshot
            path = root / 'main.crk'; source = 'fn main()->i32{return 7}'
            path.write_text(source)
            session = SemanticSession(max_entries=1)
            expected = session.compile(path).dump()
            before = (session.hits, session.misses, session.size)
            snapshot = next(iter(session._entries.values()))
            attempts = []
            class SnapshotFailure(Exception): pass
            def fail_snapshot(self, value, shared):
                assert type(value) is ProgramIR
                attempts.append(value)
                raise SnapshotFailure('snapshot allocation failed')
            path.write_text('fn main()->i32{return 9}')
            with patch.object(_Snapshot, '__init__', fail_snapshot):
                try: session.compile(path)
                except SnapshotFailure: pass
                else: raise AssertionError('failed snapshot was published')
            assert len(attempts) == 1
            assert (session.hits, session.misses, session.size) == before
            assert next(iter(session._entries.values())) is snapshot
            path.write_text('fn main()->i32{return true}')
            for _ in range(2):
                try: session.compile(path)
                except Fault: pass
                else: raise AssertionError('failed edited compile was cached')
                assert (session.hits, session.misses, session.size) == before
                assert next(iter(session._entries.values())) is snapshot
            path.write_text(source)
            assert session.compile(path).dump() == expected
            assert (session.hits, session.misses, session.size) == (1,1,1)
            path.write_text('fn main()->i32{return 9}')
            session.compile(path)
            assert (session.hits, session.misses, session.size) == (1,2,1)
        ''')

    def test_downstream_emission_and_profile_validation_do_not_mutate_snapshot(self):
        self.client('''
            from crank_lang.backends.c.backend import CBackend
            from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
            from crank_lang.backends.shared.resource_profile import prepare_freestanding
            from tools.bench.benchmark_semantic_session import canonical_ir_sha256
            path = root / 'main.crk'; path.write_text('fn main()->i32{return 7}')
            session = SemanticSession(max_entries=1)
            first = session.compile(path)
            expected = canonical_ir_sha256(first)
            CBackend(first).generate()
            DirectWasmBackend(first).generate()
            prepare_freestanding(first)
            CBackend(first,profile='freestanding').generate()
            first.functions['main'].attrs['downstream_poison'] = ['mutable']
            first.source_inputs.clear()
            second = session.compile(path)
            assert canonical_ir_sha256(second) == expected
            assert (session.hits,session.misses,session.size) == (1,1,1)
        ''')

    def test_bounded_lru_clear_close_and_successful_only_publication(self):
        self.client('''
            from crank_lang.frontend.frontend import Fault
            session = SemanticSession(max_entries=2)
            paths = [root / (str(i) + '.crk') for i in range(3)]
            for i, p in enumerate(paths): p.write_text('fn main()->i32{return ' + str(i) + '}')
            session.compile(paths[0]); session.compile(paths[1]); session.compile(paths[0])
            session.compile(paths[2])
            assert session.size == 2
            session.compile(paths[0])
            assert session.hits == 2
            session.compile(paths[1])
            assert session.misses == 4
            paths[1].write_text('fn main()->i32{return true}')
            before = (session.hits, session.misses, session.size)
            for _ in range(2):
                try: session.compile(paths[1])
                except Fault: pass
                else: raise AssertionError('failed result reused')
            assert before == (session.hits, session.misses, session.size)
            session.clear(); assert session.size == 0
            session.compile(paths[0]); assert session.misses == 5
            session.close(); assert session.size == 0
            try: session.compile(paths[0])
            except CompilerDrift: pass
            else: raise AssertionError('closed session used')
        ''')

    def test_edit_of_an_imported_constant_rechecks_the_dependent_module(self):
        self.client('''
            from tools.bench.benchmark_semantic_session import canonical_ir_sha256
            from crank_lang.frontend.frontend import Fault
            from crank_lang.ir.ir import lower
            from crank_lang.frontend.modules import compile_path
            session = SemanticSession()
            entry = root / 'main.crk'; library = root / 'lib.crk'
            entry.write_text('import lib.{BASE}\\nconst LIMIT: i32 = BASE * 2\\nfn main()->i32{return LIMIT}')
            def fresh():
                _, checker, diagnostics, _ = compile_path(entry)
                assert not diagnostics
                return canonical_ir_sha256(lower(checker))
            library.write_text('export const BASE: i32 = 4')
            first = canonical_ir_sha256(session.compile(entry))
            assert canonical_ir_sha256(session.compile(entry)) == first == fresh() and session.hits == 1
            library.write_text('export const BASE: i32 = 5')
            second = canonical_ir_sha256(session.compile(entry))
            assert second != first and second == fresh() and session.misses == 2
            library.write_text('export const BASE: i32 = 2147483647')
            try: session.compile(entry)
            except Fault as error: assert error.diagnostic.code == 'E706', error.diagnostic.code
            else: raise AssertionError('overflow through an edited constant accepted')
            library.write_text('export const BASE: i32 = 5')
            assert canonical_ir_sha256(session.compile(entry)) == second
        ''')

    def test_private_edits_and_semantic_lifetime_generic_failures_after_hit(self):
        self.client('''
            import os
            from crank_lang.frontend.frontend import Fault
            session = SemanticSession()
            entry = root / 'main.crk'; library = root / 'lib.crk'
            entry.write_text('import lib.{value}\\nfn main()->i32{return value()}')
            library.write_text('export fn value()->i32{return helper()} fn helper()->i32{return 1}')
            session.compile(entry); session.compile(entry)
            previous = library.stat()
            library.write_text(library.read_text().replace('return 1', 'return 2'))
            os.utime(library, ns=(previous.st_atime_ns, previous.st_mtime_ns))
            session.compile(entry); assert session.misses == 2
            errors = [
                'fn main()->i32{return true}',
                'fn mod(comptime T:Type,a:T,b:T)->T{return a%b} fn main()->f64{return mod(f64,7.0,3.0)}',
                'fn consume(b:Buffer(u8)){} fn main()->!void {let b=try buffer(u8,1) consume(move b) consume(move b) return}',
                'fn bad()->ref i32 {let value=7 return ref value}',
            ]
            for source in errors:
                entry.write_text(source)
                before = (session.misses, session.size)
                try: session.compile(entry)
                except Fault: pass
                else: raise AssertionError('semantic failure cached or skipped')
                assert before == (session.misses, session.size)
            entry.write_text('import lib.{value}\\nfn main()->i32{return value()}')
            session.compile(entry); assert session.hits == 2
            library.write_text('fn value()->i32{return 2}')
            try: session.compile(entry)
            except Fault as error: assert error.diagnostic.code == 'E204'
            else: raise AssertionError('privacy failure skipped')
        ''')

    def test_new_core_shadow_and_entry_symlink_retarget_miss(self):
        self.client('''
            session = SemanticSession()
            entry = root / 'main.crk'
            entry.write_text('import core.text.{Text}\\nfn main(){}')
            session.compile(entry); session.compile(entry)
            shadow = root / 'core/text.crk'; shadow.parent.mkdir()
            shadow.write_text('export type Text {value:i32}')
            ir = session.compile(entry)
            assert str(shadow) in ir.source_inputs
            assert session.misses == 2
            a = root / 'a.crk'; b = root / 'b.crk'; link = root / 'link.crk'
            a.write_text('fn main(){}'); b.write_text(a.read_text())
            link.symlink_to(a); session.compile(link)
            link.unlink(); link.symlink_to(b); session.compile(link)
            assert session.misses == 4
        ''')

    def test_ordinary_import_and_preloaded_compiler_are_rejected(self):
        code = ('import sys; sys.path.insert(0, ' + repr(str(ROOT)) + '); '
                'from crank_lang.incremental.semantic_session import SemanticSession, CompilerDrift; '
                'SemanticSession()')
        result = subprocess.run([sys.executable, '-I', '-S', '-c', code], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('strict source bootstrap', result.stderr)
        code = ('import sys, runpy; sys.path.insert(0, ' + repr(str(ROOT)) + '); from crank_lang.frontend import frontend; '
                'sys.argv=[' + repr(str(ROOT / 'crank_lang/incremental/semantic_session.py')) + ',"unused.py"]; '
                'runpy.run_path(sys.argv[0],run_name="__main__")')
        result = subprocess.run([sys.executable, '-I', '-S', '-c', code], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('already imported', result.stderr)

    def test_lazy_import_ignores_timestamp_valid_stale_bytecode(self):
        compiler = self.compiler_copy()
        path = compiler / 'crank_lang/semantics/origins.py'
        source = path.read_bytes()
        path.write_bytes(b'raise RuntimeError("stale bytecode")\n#' + b'x' * (len(source) - 36))
        # Match the original byte length exactly, retaining the stale pyc header.
        path.write_bytes(path.read_bytes()[:len(source)].ljust(len(source), b'x'))
        py_compile.compile(str(path), doraise=True)
        previous = path.stat()
        path.write_bytes(source)
        os.utime(path, ns=(previous.st_atime_ns, previous.st_mtime_ns))
        self.client('''
            import sys
            session = SemanticSession()
            assert 'crank_lang.semantics.origins' not in sys.modules
            path = root / 'main.crk'; path.write_text('fn main(){}')
            session.compile(path)
            from crank_lang.semantics import origins
            assert type(origins.__loader__).__name__ == '_PinnedLoader'
        ''', compiler)

    def test_compiler_drift_permanently_invalidates_even_after_restore(self):
        compiler = self.compiler_copy()
        self.client('''
            from crank_lang.incremental import semantic_session
            session = SemanticSession()
            path = root / 'main.crk'; path.write_text('fn main(){}')
            session.compile(path)
            implementation = Path(semantic_session.__file__).parents[1] / 'ir/ir.py'
            source = implementation.read_bytes()
            implementation.write_bytes(source + b'\\n# drift\\n')
            try:
                try: session.compile(path)
                except CompilerDrift: pass
                else: raise AssertionError('compiler drift accepted')
                assert session.size == 0
            finally: implementation.write_bytes(source)
            session.clear()
            try: session.compile(path)
            except CompilerDrift: pass
            else: raise AssertionError('invalidated session repinned')
        ''', compiler)

    def test_source_change_during_hit_copy_returns_no_stale_result(self):
        self.client('''
            from unittest.mock import patch
            from crank_lang.incremental.semantic_dependencies import DependencyChanged
            from crank_lang.incremental.semantic_session import _Snapshot
            session = SemanticSession(reuse_verified_discovery=False)
            path = root / 'main.crk'; source = 'fn main()->i32{return 1}'
            path.write_text(source); session.compile(path)
            original = _Snapshot.thaw
            def mutate(self):
                result = original(self)
                path.write_text('fn main()->i32{return 2}')
                return result
            with patch.object(_Snapshot, 'thaw', mutate):
                try: session.compile(path)
                except DependencyChanged: pass
                else: raise AssertionError('stale result returned')
            assert (session.hits, session.misses, session.size) == (0, 1, 1)
            path.write_text(source); session.compile(path)
            assert session.hits == 1
        ''')

    def test_source_change_during_reused_hit_copy_rediscovers(self):
        self.client('''
            from unittest.mock import patch
            from crank_lang.frontend.modules import compile_path
            from crank_lang.ir.ir import lower
            from crank_lang.incremental.semantic_session import _Snapshot
            session = SemanticSession()
            path = root / 'main.crk'
            path.write_text('fn main()->i32{return 1}'); session.compile(path)
            original = _Snapshot.thaw
            def mutate(self):
                result = original(self)
                path.write_text('fn main()->i32{return 2}')
                return result
            with patch.object(_Snapshot, 'thaw', mutate):
                result = session.compile(path)
            assert result.dump() == lower(compile_path(path)[1]).dump()
            assert (session.hits, session.misses, session.size) == (0, 2, 1)
        ''')

    def test_unpicklable_snapshot_falls_back_to_private_tree_and_types_stay_shared(self):
        self.client('''
            import pickle
            from unittest.mock import patch
            from crank_lang.incremental import semantic_session
            from crank_lang.frontend.frontend import Ty
            path = root / 'main.crk'
            path.write_text('fn main()->i32{let p = 7 return p}')
            for unpicklable in (False, True):
                semantic_session._CREATED = False
                session = SemanticSession(max_entries=1)
                if unpicklable:
                    with patch('pickle.Pickler', side_effect=pickle.PicklingError('no')):
                        first = session.compile(path)
                else:
                    first = session.compile(path)
                snapshot = next(iter(session._entries.values()))
                assert (snapshot.data is None) == unpicklable
                assert (snapshot.tree is None) != unpicklable
                expected = first.dump()
                hit = session.compile(path)
                assert hit.dump() == expected
                main, cached = hit.functions['main'], first.functions['main']
                assert main is not cached and main.token is not cached.token
                assert type(main.attrs['return']) is Ty
                assert main.attrs['return'] is cached.attrs['return']
                main.value = 'caller-mutated'; main.token.file = 'caller-mutated.crk'
                main.children.clear(); main.attrs.clear()
                hit.functions.clear(); hit.binding_info.clear()
                first.functions.clear()
                assert session.compile(path).dump() == expected
                assert (session.hits, session.misses, session.size) == (2, 1, 1)
                session.close()
        ''')

    def test_cached_native_source_restrictions_remain_enforced(self):
        self.client('''
            from crank_lang.frontend.frontend import Fault, reject_foreign_features
            from crank_lang.backends.shared.resource_profile import prepare_freestanding
            session = SemanticSession()
            path = root / 'main.crk'
            path.write_text('extern "C" fn foreign_value(x:i32)->i32; fn main()->i32{unsafe {return foreign_value(1)}}')
            session.compile(path)
            ir = session.compile(path)
            assert ir.source_native_only_token.file == str(path)
            for validate in (lambda: reject_foreign_features(ir, 'wasm'), lambda: prepare_freestanding(ir)):
                try: validate()
                except Fault as error: assert error.diagnostic.code == 'E212'
                else: raise AssertionError('target restriction lost')
        ''')
