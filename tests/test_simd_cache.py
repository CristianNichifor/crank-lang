"""SIMD operations and shape changes obey the existing cache contracts."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path
from crank_lang.incremental.module_cache import CachedStore
from crank_lang.ir.ir import lower

ROOT = Path(__file__).resolve().parents[1]
PROVIDER = '''import "base:simd"
pub fn vector(x: i32) -> simd.Vector(i32, 4) {
    return simd.from_array([4]i32 { x, x + 1, x + 2, x + 3 })
}
'''
READER = '''import "base:simd"
fn lane(comptime T: Type, comptime N: usize, comptime L: usize,
        v: simd.Vector(T, N)) -> T {
    return simd.extract(v, L)
}
pub fn read(v: simd.Vector(i32, 4)) -> i32 {
    return lane(i32, 4, 0, v)
}
'''
MAIN = '''import provider.{vector}
import reader.{read}
fn keep(x: i32) -> i32 { return x + 10 }
fn main() -> i32 { return keep(read(vector(5))) }
'''


def diagnostic_key(diagnostic):
    return diagnostic.code, diagnostic.message, diagnostic.token.file, diagnostic.token.start


class SimdCacheTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.provider = self.root / "provider.crk"
        self.reader = self.root / "reader.crk"
        self.entry = self.root / "main.crk"
        self.provider.write_text(PROVIDER)
        self.reader.write_text(READER)
        self.entry.write_text(MAIN)

    def test_module_cache_reuses_compiler_module_and_invalidates_changed_shape(self):
        key_home = self.root / "private-cache-home"

        def fresh_diagnostics():
            try:
                _, checker, diagnostics, _ = compile_path(self.entry)
                if diagnostics:
                    return [diagnostic_key(diagnostic) for diagnostic in diagnostics]
                lower(checker)
                return []
            except Fault as fault:
                return [diagnostic_key(fault.diagnostic)]

        def check():
            store = CachedStore(self.entry)
            found = store.check()
            store.save()
            self.assertEqual([diagnostic_key(d) for d in found.diagnostics], fresh_diagnostics())
            return found

        with patch.dict(os.environ, {"XDG_CACHE_HOME": str(key_home)}):
            cold = check()
            self.assertIsNone(cold.whole)
            self.assertEqual(set(cold.modules), set(map(str, (self.provider, self.reader, self.entry))))
            warm = check()
            self.assertIsNone(warm.whole)
            self.assertEqual(warm.modules, [])

            # A lane-only change is checked in its module, without invalidating
            # the unchanged importer's ordinary function interface.
            self.reader.write_text(READER.replace("lane(i32, 4, 0,", "lane(i32, 4, 1,"))
            edited = check()
            self.assertIsNone(edited.whole)
            self.assertEqual(edited.modules, [str(self.reader)])
            self.assertEqual(check().modules, [])

            # A valid provider changes its lane type. Its old importer must
            # now fail rather than reusing a checked signature of equal size.
            self.provider.write_text(PROVIDER.replace("i32", "u32"))
            rejected = check()
            self.assertTrue(rejected.diagnostics)
            self.assertEqual(rejected.diagnostics[0].code, "E103")

            self.provider.write_text(PROVIDER)
            recovered = check()
            self.assertFalse(recovered.diagnostics)
            self.assertIsNone(recovered.whole)
            self.assertEqual(check().modules, [])

    def test_semantic_and_function_reuse_match_fresh_operations_and_rejections(self):
        # The trusted session producers are available in the isolated compiler
        # process, mirroring the existing incremental function tests.
        script = self.root / "client.py"
        client = textwrap.dedent(r'''
            from pathlib import Path
            from crank_lang.backends.c.backend import CBackend
            from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
            from crank_lang.frontend.frontend import Fault
            from crank_lang.frontend.modules import ModuleLoader
            from crank_lang.incremental.incremental_functions import FunctionReuseSession
            from crank_lang.incremental.semantic_session import SemanticSession
            from crank_lang.interpreter.runtime import Interpreter
            from crank_lang.ir.ir import lower
            from tools.bench.benchmark_semantic_session import canonical_ir_sha256

            root = Path(__file__).parent
            entry, reader, provider = (root / name for name in
                                       ("main.crk", "reader.crk", "provider.crk"))
            original_reader, original_provider = reader.read_text(), provider.read_text()

            def fresh(stable):
                _, checker, diagnostics, _ = ModuleLoader(stable_identities=stable).load(entry)
                if diagnostics:
                    d = diagnostics[0]
                    raise Fault(d.code, d.message, d.token, d.hint)
                return lower(checker, stable_bindings=stable)

            def outcome(compile):
                try:
                    ir = compile()
                except Fault as fault:
                    d = fault.diagnostic
                    return ("fault", d.code, d.message, d.token.file, d.token.start)
                return (
                    "ir", Interpreter(ir).run("main"), canonical_ir_sha256(ir),
                    CBackend(ir).generate(), DirectWasmBackend(ir).generate(),
                )

            stable = STABLE_MODE
            session = FunctionReuseSession() if stable else SemanticSession(reuse_verified_discovery=True)
            reused = []

            def compile():
                result = session.compile(entry)
                if stable:
                    reused.append(result.snapshot_hits)
                return result.ir if stable else result

            reader.write_text(original_reader)
            provider.write_text(original_provider)
            revisions = [
                (original_reader, original_provider, ("ir", 15)),
                (original_reader.replace("lane(i32, 4, 0,", "lane(i32, 4, 2,"),
                 original_provider, ("ir", 17)),
                (original_reader.replace("lane(i32, 4, 0,", "lane(i32, 4, 4,"),
                 original_provider, ("fault", "E386")),
                (original_reader, original_provider.replace("i32", "u32"),
                 ("fault", "E103")),
                (original_reader, original_provider, ("ir", 15)),
            ]
            for reader_text, provider_text, expected in revisions:
                reader.write_text(reader_text)
                provider.write_text(provider_text)
                wanted = outcome(lambda: fresh(stable))
                assert wanted[:2] == expected, wanted[:2]
                cold, warm = outcome(compile), outcome(compile)
                assert cold == warm == wanted, (
                    stable, expected, cold[:3], warm[:3], wanted[:3])
            if stable:
                assert max(reused) >= 1, reused
            else:
                assert session.hits >= 3, session.hits
        ''')
        for stable in (False, True):
            with self.subTest(stable=stable):
                script.write_text(client.replace('STABLE_MODE', repr(stable)))
                result = subprocess.run(
                    [sys.executable, "-I", "-S", str(ROOT / "crank_lang/incremental/compiler_bootstrap.py"), str(script)],
                    capture_output=True, text=True, timeout=90,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
