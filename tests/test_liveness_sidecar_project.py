"""The scalar pilot coexists with owning/generic code across module edits."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import CBackend
from tools.bench.benchmark_semantic_session import canonical_ir_sha256
from crank_lang.frontend.frontend import Fault
from crank_lang.ir.ir import _lower_owned_fresh
from crank_lang.semantics import liveness
from crank_lang.incremental import liveness_sidecar as pilot
from crank_lang.frontend.modules import ModuleLoader


FILES = {
    'main.crk': '''
import worker.{make, score, Error}
export fn adjust(value:i32)->i32 { return value+1 }
fn main()->Error!i32 {
    mut row=try make(7)
    return adjust(score(mut row))
}
''',
    'model.crk': '''
pub enum State { Idle, Ready(i32) }
pub type Row { id:i32, bytes:Buffer(u8), state:State }
export fn identity(comptime T:Type, value:T)->T { return value }
''',
    'worker.crk': '''
import model.{Row, State, identity}
import "base:mem"
pub error Error { include mem.Error }
export fn make(seed:i32)->Error!Row {
    mut heap = system_allocator()
    mut bytes=try buffer.reserve(u8,mut heap,2)
    try buffer.push(mut bytes,3 as u8)
    return Row{id:identity(i32,seed),bytes:move bytes,state:State.Ready(seed)}
}
export fn score(row:mut Row)->i32 {
    mut total=row.id+row.bytes[0] as i32
    match row.state {
        State.Idle {}
        State.Ready(n) { total+=n }
    }
    return total
}
''',
}


class LivenessSidecarProjectTests(unittest.TestCase):
    def test_connected_owning_project_preserves_edits_and_rejection(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, source in FILES.items():
                (root / name).write_text(source)

            def compile_result(adapted):
                _, checker, diagnostics, _ = ModuleLoader(stable_identities=True).load(root / 'main.crk')
                self.assertEqual(diagnostics, [], [item.message for item in diagnostics])
                if adapted:
                    with patch.object(liveness, 'analyze_liveness', pilot._analyze_liveness_with_sidecars), \
                         patch.object(pilot, '_solve', wraps=pilot._solve) as solves:
                        ir = _lower_owned_fresh(checker, stable_bindings=True)
                    self.assertGreater(solves.call_count, 0)
                else:
                    ir = _lower_owned_fresh(checker, stable_bindings=True)
                backend = CBackend(ir)
                source, manifest = backend.generate()
                return (canonical_ir_sha256(ir), source, manifest, backend.native_header,
                        tuple(backend.native_modules.items()), backend.native_entry)

            previous = compile_result(False)
            self.assertEqual(compile_result(True), previous)
            for filename, old, new in (
                ('main.crk', 'return value+1', 'return value+2'),
                ('model.crk', 'id:i32, bytes:Buffer(u8), state:State',
                 'state:State, bytes:Buffer(u8), id:i32'),
                ('model.crk', 'return value }', 'let copy=value return copy }'),
            ):
                with self.subTest(edit=filename, before=old):
                    path = root / filename
                    text = path.read_text()
                    self.assertIn(old, text)
                    path.write_text(text.replace(old, new))
                    expected = compile_result(False)
                    self.assertNotEqual(expected, previous)
                    self.assertEqual(compile_result(True), expected)
                    previous = expected

            worker = root / 'worker.crk'
            good = worker.read_text()
            worker.write_text(good.replace('bytes:move bytes', 'bytes:bytes'))
            diagnostics = []
            for adapted in (False, True):
                with self.assertRaises(Fault) as caught:
                    compile_result(adapted)
                diagnostic = caught.exception.diagnostic
                diagnostics.append((diagnostic.code, diagnostic.message,
                                    diagnostic.token.file, diagnostic.token.start,
                                    diagnostic.token.end))
            self.assertEqual(diagnostics[0], diagnostics[1])
            worker.write_text(good)
            self.assertEqual(compile_result(True), previous)
