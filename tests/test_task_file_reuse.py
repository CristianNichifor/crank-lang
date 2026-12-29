"""The guarded read-pair proof survives incremental checks and C emission."""
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1]
PROGRAM = '''import "core:host" as core_host
import "core:fs"
import "core:dir"
import "core:path"
error Error { include fs.Error, include task.Error, include path.Error }
fn scalar(n: i32) -> i32 { return n + 1 }
fn work(host: ref Host, left: mut core_host.FileAccess, right: mut core_host.FileAccess,
        a: mut []u8, b: mut []u8, offset: u64) -> Error!void {
    let alias = mut right
    try task_scope tasks = task.scope(task.parallel(host), task.Policy.join_all) {
        let first = try spawn tasks, fs.read(mut left, mut a)
        let second = try spawn tasks, fs.read_at(mut alias, mut b, offset)
    }
}
fn main(host: Host) -> Error!void {
    mut heap = system_allocator()
    let left_path = try path.parse(mut heap, "left")
    let right_path = try path.parse(mut heap, "right")
    mut left = try dir.open_read(host.files, left_path)
    defer fs.discard(move left)
    mut right = try dir.open_read(host.files, right_path)
    defer fs.discard(move right)
    mut a = [8]u8 { 0, 0, 0, 0, 0, 0, 0, 0 }
    mut b = [8]u8 { 0, 0, 0, 0, 0, 0, 0, 0 }
    try work(ref host, mut left, mut right, mut a[0..8], mut b[0..8], 0)
    print(scalar(1))
}
'''
SECOND = 'let second = try spawn tasks, fs.read_at(mut alias, mut b, offset)'


class TaskFileReuseTests(unittest.TestCase):
    def client(self, body):
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'client.py'
            script.write_text(
                'from pathlib import Path\n'
                'from crank_lang.semantics.task_file_candidates import file_read_pair\n'
                'root = Path(__file__).parent\n'
                f'program = {PROGRAM!r}\n'
                f'second = {SECOND!r}\n'
                'negative = program.replace(second, \'print("inline")\\n        \' + second)\n'
                'entry = root / "main.crk"\n'
                'entry.write_text(program, encoding="utf-8")\n'
                + textwrap.dedent(body), encoding='utf-8')
            result = subprocess.run([sys.executable, '-I', '-S',
                                     str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'), str(script)],
                                    capture_output=True, text=True, timeout=90)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_function_reuse_recomputes_complete_loans(self):
        self.client('''
            from copy import copy
            from crank_lang.incremental.incremental_functions import FunctionReuseSession
            from crank_lang.ir.immutable_ir import freeze_function, thaw_function_with_context

            def scope_of(function):
                return next(node for node in function.children if node.attrs.get('match_scope'))

            def facts(ir, scope):
                executor, first, second = scope.attrs['body'][:3]
                assert file_read_pair(scope, ir) == (executor, first, second)
                result = []
                for spawn in (first, second):
                    holds = set(spawn.children[0].attrs['task_holds'])
                    origins = ir.binding_info[spawn.attrs['binding']]['origins']
                    assert holds == origins
                    result.append(holds)
                assert len(result[0]) == 2 and len(result[1]) == 3
                return result

            session = FunctionReuseSession()
            cold = session.compile(entry)
            warm = session.compile(entry)
            assert cold.lowered_body_hits == 0
            assert warm.lowered_body_hits > 0
            assert warm.snapshot('scalar') is cold.snapshot('scalar')
            assert all(snapshot.name != 'work' for snapshot in warm.snapshots)
            expected = facts(cold.ir, scope_of(cold.ir.functions['work']))
            assert facts(warm.ir, scope_of(warm.ir.functions['work'])) == expected

            # The explicit snapshot adapter preserves detached binding metadata
            # and the shape of the task call's complete loan list.
            snapshot = freeze_function(warm.ir, 'work')
            function, bindings, _ = thaw_function_with_context(snapshot)
            detached = copy(warm.ir)
            detached.binding_info = bindings
            assert facts(detached, scope_of(function)) == expected

            # Corrupt caller-owned IR, then change source. Neither the old
            # proof nor the caller's mutation may escape into the next check.
            _, _, handle = scope_of(warm.ir.functions['work']).attrs['body'][:3]
            warm.ir.binding_info[handle.attrs['binding']]['origins'].clear()
            entry.write_text(negative, encoding='utf-8')
            edited = session.compile(entry)
            assert edited.snapshot('scalar') is warm.snapshot('scalar')
            assert file_read_pair(scope_of(edited.ir.functions['work']), edited.ir) is None

            # A different valid loan shape must also be computed anew, even
            # while the unrelated scalar retains its checked snapshot.
            direct = program.replace('    let alias = mut right\\n', '').replace('mut alias,', 'mut right,')
            entry.write_text(direct, encoding='utf-8')
            revised = session.compile(entry)
            revised_scope = scope_of(revised.ir.functions['work'])
            pair = file_read_pair(revised_scope, revised.ir)
            assert pair is not None
            revised_second = pair[2]
            held = set(revised_second.children[0].attrs['task_holds'])
            assert len(held) == 2
            assert held == revised.ir.binding_info[revised_second.attrs['binding']]['origins']
            assert revised.snapshot('scalar') is edited.snapshot('scalar')
            entry.write_text(program, encoding='utf-8')
            recovered = session.compile(entry)
            assert facts(recovered.ir, scope_of(recovered.ir.functions['work'])) == expected
            session.close()
        ''')

    def test_c_reuse_and_bundle_invalidation_preserve_guard_decision(self):
        self.client('''
            from unittest.mock import patch
            from crank_lang.backends.c import backend
            from crank_lang.backends.c.emitted_c import CEmissionSession
            from crank_lang.frontend.modules import ModuleLoader
            from crank_lang.ir.ir import lower
            from types import SimpleNamespace

            def bundle(result):
                return (result.source, result.manifest, result.native_header,
                        result.native_modules, result.native_entry)

            def check_guard(result, expected):
                assert ('uni_task_file_pair(' in result.source) == expected
                assert ('uni_task_file_pair(' in result.native_header) == expected
                assert any('uni_task_file_pair(' in module for module in result.native_modules.values()) == expected

            # Keep the mock fixed for the lifetime of a producer: the test
            # seam isn't itself a source input or a supported runtime option.
            def fresh(path):
                _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(path)
                assert not diagnostics
                emitter = backend.CBackend(lower(checker, stable_bindings=True))
                source, manifest = emitter.generate()
                return SimpleNamespace(source=source, manifest=manifest,
                                       native_header=emitter.native_header,
                                       native_modules=emitter.native_modules,
                                       native_entry=emitter.native_entry)

            ordinary = fresh(entry)
            check_guard(ordinary, False)
            entry.write_text(negative, encoding='utf-8')
            negative_baseline = fresh(entry)
            check_guard(negative_baseline, False)
            scalar = root / 'scalar.crk'
            scalar.write_text('fn main() -> i32 { return 7 }', encoding='utf-8')
            scalar_baseline = fresh(scalar)
            entry.write_text(program, encoding='utf-8')

            with patch.object(backend, 'TASK_FILE_PAIR_EXPERIMENT', True):
                session = CEmissionSession()
                cold = session.compile(entry)
                warm = session.compile(entry)
                assert cold.body_hits == 0 and warm.body_hits > 0
                check_guard(cold, True)
                assert bundle(cold) == bundle(warm)
                entry.write_text(negative, encoding='utf-8')
                edited = session.compile(entry)
                assert edited.body_hits > 0
                check_guard(edited, False)
                assert bundle(edited) == bundle(negative_baseline)
                assert bundle(session.compile(scalar)) == bundle(scalar_baseline)

                entry.write_text(program, encoding='utf-8')
                first = session.emit(entry)
                hit = session.emit(entry)
                assert not first.bundle_reused and hit.bundle_reused
                check_guard(hit, True)
                assert bundle(first) == bundle(hit) == bundle(cold)
                entry.write_text(negative, encoding='utf-8')
                edited = session.emit(entry)
                assert not edited.bundle_reused
                check_guard(edited, False)
                assert bundle(edited) == bundle(negative_baseline)
                # Reuse a guarded branch, then move it under a while, which
                # must discard the pair even though its own body is identical.
                branch = program.replace('    try task_scope', '    if offset == 0 { try task_scope')
                branch = branch.replace(second, second + ' }')
                loop = branch.replace('if offset == 0', 'while offset == 0')
                values = branch.replace('if offset == 0', 'for pos in [2]u64 { 0, 1 }')
                counted = branch.replace('if offset == 0', 'for pos in 0..offset')
                latched = counted.replace('try task_scope', 'if pos == 1 { continue } try task_scope')
                for text, expected in ((branch, True), (loop, False), (values, True), (counted, True),
                                       (latched, False), (counted, True), (loop, False), (branch, True)):
                    entry.write_text(text, encoding='utf-8')
                    changed = session.emit(entry)
                    assert not changed.bundle_reused
                    check_guard(changed, expected)
                    assert bundle(changed) == bundle(fresh(entry))
                    assert session.emit(entry).bundle_reused
                session.close()
        ''')

    def test_group_scope_and_runtime_dependencies_are_recomputed_together(self):
        fixture = ROOT / 'tests/fixtures/task-file-read-group.crk'
        self.client(f"""
            from unittest.mock import patch
            from crank_lang.backends.c import backend
            from crank_lang.backends.c.emitted_c import CEmissionSession

            group = Path({str(fixture)!r}).read_text()
            refused = group.replace('let fourth =', 'print("inline") let fourth =')
            with patch.object(backend, 'TASK_FILE_PAIR_EXPERIMENT', True):
                session = CEmissionSession()
                for text, enabled in ((group, True), (refused, False), (group, True)):
                    entry.write_text(text, encoding='utf-8')
                    changed = session.emit(entry)
                    assert not changed.bundle_reused
                    assert ('uni_task_file_group(' in changed.native_header) == enabled
                    assert any('uni_task_file_group(' in unit for unit in changed.native_modules.values()) == enabled
                    warm = session.emit(entry)
                    assert warm.bundle_reused and warm.source == changed.source
                    assert ('uni_task_files_distinct(' in warm.native_header) == enabled
                session.close()
        """)


if __name__ == '__main__':
    unittest.main()
