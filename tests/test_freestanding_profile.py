"""Public build API, reachability and binary evidence for freestanding core Wasm."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import build as clang_build, release_source_name
from crank_lang.backends.c.build_facts import name_files
from crank_lang.backends.direct_wasm.direct_wasm import build as direct_build
from crank_lang.frontend.frontend import Fault, compile_source
from crank_lang.ir.ir import lower
from crank_lang.frontend.modules import compile_path
from crank_lang.backends.shared.resource_profile import verify_freestanding_wasm, wasm_opcode_counts
from crank_lang.backends.direct_wasm.wasm_binary import BLOCK_VOID, Module, OP, const, memory_init, uleb


ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which('node')
CLANG = shutil.which('clang')
OBJDUMP = shutil.which('llvm-objdump')
ENGINES = ('direct', 'clang') if CLANG else ('direct',)

# Use the platform's module inspector and instantiate without the project's
# adapter. A missing import cannot be silently satisfied by the test harness.
NODE_PROBE = """
const fs = require('node:fs');
const [dir, calls] = process.argv.slice(1);
const manifest = JSON.parse(fs.readFileSync(dir + '/module.json'));
const mod = new WebAssembly.Module(fs.readFileSync(dir + '/module.wasm'));
const imports = WebAssembly.Module.imports(mod);
const values = [];
if (imports.length === 0) {
    const {exports} = new WebAssembly.Instance(mod, {});
    for (const [name, args] of JSON.parse(calls))
        values.push(exports[manifest[name].symbol](...args) ?? null);
}
console.log(JSON.stringify({imports, values}));
"""

PURE = """
    import "base:mem"
    error Error { include mem.Error, E = "@@" }
    type Pair { data: [2]i32 }
    context Offset { n: i32 }
    fn adjusted(pair: Pair) -> i32 using Offset {
        return pair.data[1] + context.n
    }
    fn answer(x: i32) -> Error!i32 {
        if x < 0 { fail Error.E }
        with Offset = Offset {n: 2} {
            return adjusted(Pair {data: [2]i32 {3, x}})
        }
    }
    fn count(n: i32) -> i32 {
        if n == 0 { return 0 }
        return count(n - 1) + 1
    }
    export extern "C" fn probe(x: i32) -> i32 { return (answer(x) catch -64) + count(2) }
    fn main() -> Error!i32 { return try answer(-1) }
    test "pure export" { assert_equal(probe(38), 42) }
    fn __test_unreachable() { print(live_allocations()) }
    fn unused() -> Error!Buffer(u8) { mut heap = system_allocator() return try buffer(u8, mut heap, 8) }
"""


class FreestandingProfileTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()

    def checked(self, source):
        _, _, checker, diagnostics = compile_source(source)
        self.assertEqual(diagnostics, [], '\n'.join(d.message for d in diagnostics))
        return lower(checker)

    def named_files(self, ir, dump):
        """dump with each source file named as module.ir.json names it (build.json, "inputs")."""
        named = json.loads(json.dumps(dump))
        folder, collections = getattr(ir, 'source_folder', None), getattr(ir, 'source_collections', ())
        if folder is not None:
            name_files(named, lambda file: release_source_name(file, folder, collections))
        return named

    def build(self, engine, ir, out, **options):
        if engine == 'direct':
            return direct_build(ir, out, **options)
        return clang_build(ir, out, target='wasm', **options)

    def inspect(self, output, cases=()):
        if not NODE:
            self.skipTest('Node required to validate and instantiate the module')
        result = subprocess.run([NODE, '-e', NODE_PROBE, output, json.dumps(cases)],
                                capture_output=True, text=True, timeout=60, check=True)
        return json.loads(result.stdout)

    def test_drop_bodies_are_reachable(self):
        source = """import "base:cleanup"
type Noisy { id: i32 }
impl cleanup.Cleanup for Noisy { fn cleanup(self: mut Self) { BODY } }
type Holder { inner: Noisy }
fn leaf() -> i32 {
    let held = Holder { inner: Noisy { id: 3 } }
    return held.inner.id
}
export extern "C" fn probe() -> i32 { return leaf() }
"""
        def program(body):
            path = self.directory / 'main.crk'
            path.write_text(source.replace('BODY', body))
            _, checker, diagnostics, _ = compile_path(path)
            self.assertEqual(diagnostics, [])
            return lower(checker)
        targets = [(engine, lambda ir, out, engine=engine: self.build(engine, ir, out, profile='freestanding'))
                   for engine in ENGINES]
        if CLANG: targets.append(('native', lambda ir, out: clang_build(ir, out, target='native', profile='freestanding')))
        for name, build in targets:
            with self.subTest(target=name):
                with self.assertRaises(Fault) as caught: build(program('print(self.id)'), self.directory / f'loud-{name}')
                self.assertEqual(caught.exception.diagnostic.code, 'P001')
                self.assertIn('probe -> leaf -> cleanup__Cleanup__Noisy__cleanup -> print', caught.exception.diagnostic.message)
                out = self.directory / name
                build(program('self.id = 0'), out)
                if name != 'native': self.assertEqual(self.inspect(out, [('probe', [])]), {'imports': [], 'values': [3]})

    def test_byte_search_needs_no_library(self):
        ir = self.checked("""
    fn find(data: []u8, byte: u8, from: usize) -> usize { return bytes_find(data, byte, from) }
    export extern "C" fn probe(byte: i32, from: i32) -> i32 {
        let data = [19]u8 { 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 7 }
        return find(data, byte as u8, from as usize) as i32
    }
""")
        # In the first word, in the tail after two words, at the end, past it, and absent.
        calls = [('probe', [7, 0]), ('probe', [7, 7]), ('probe', [16, 0]), ('probe', [7, 19]), ('probe', [7, 40]), ('probe', [99, 0])]
        for engine in ENGINES:
            with self.subTest(engine=engine):
                out = self.directory / engine
                self.build(engine, ir, out, profile='freestanding')
                self.assertEqual(self.inspect(out, calls), {'imports': [], 'values': [6, 18, 15, 19, 19, 19]})
        if CLANG:
            # The object links no C library, so no memchr may be left in it.
            out = self.directory / 'native'
            files, _ = clang_build(ir, out, target='native', profile='freestanding')
            objects = [file for file in files if file.suffix == '.o']
            self.assertTrue(objects)
            nm = shutil.which('llvm-nm') or 'nm'
            symbols = subprocess.run([nm, '-u', *objects],
                                     capture_output=True, text=True, check=True).stdout
            self.assertNotIn('memchr', symbols)

    def test_pure_entries_and_hosted_rebuild_from_same_ir(self):
        ir = self.checked(PURE)
        before = ir.dump()
        calls = [('__run', []), ('__test_0', []), ('probe', [38]), ('probe', [-1])] * 2
        for engine in ENGINES:
            with self.subTest(engine=engine):
                out = self.directory / engine
                files, manifest = self.build(engine, ir, out, profile='freestanding')
                self.assertEqual(set(manifest), {'__run', '__test_0', 'probe'})
                self.assertEqual(self.inspect(out, calls),
                                 {'imports': [], 'values': [1, None, 42, -62] * 2})
                self.assertIn(out / 'module.profile.json', files)
                profile = json.loads((out / 'module.profile.json').read_text())
                self.assertEqual(profile['profile'], 'freestanding')
                self.assertEqual((profile['target'], profile['wasm_backend']), ('wasm', engine))
                binary = (out / 'module.wasm').read_bytes()
                self.assertEqual(profile['wasm'], {'imports': 0, 'memory_grow': 0, 'allocator': False,
                                                   'sha256': hashlib.sha256(binary).hexdigest()})
                self.assertEqual(set(profile['roots']), {'main', '__test_0', 'probe'})
                excluded = {'__test_unreachable', 'unused'}
                self.assertEqual(set(profile['excluded_functions']), excluded)
                self.assertEqual(set(profile['reachable_functions']), set(ir.functions) - excluded)
                filtered = json.loads((out / 'module.ir.json').read_text())
                self.assertEqual({fn['value'] for fn in filtered['functions']},
                                 set(profile['reachable_functions']))
                if OBJDUMP:
                    disassembly = subprocess.check_output([OBJDUMP, '-d', out / 'module.wasm'], text=True)
                    self.assertNotRegex(disassembly, r'\bmemory\.grow\b')
                self.assertEqual(ir.dump(), before)
                # Reuse the directory and IR. Fail main is audible in hosted
                # mode, and hosted IR still contains the excluded functions.
                hosted_files, hosted_manifest = self.build(engine, ir, out)
                self.assertEqual(hosted_manifest, manifest)
                self.assertNotIn(out / 'module.profile.json', hosted_files)
                self.assertFalse((out / 'module.profile.json').exists())
                self.assertTrue(self.inspect(out)['imports'])
                written = json.loads((out / 'module.ir.json').read_text())
                written.pop('c_symbols', None)  # only where the C backend ran
                written.pop('c_debug', None)  # hosted Clang debug builds
                self.assertEqual(written, self.named_files(ir, before))
                explicit_files, explicit = self.build(engine, ir, out, profile='hosted')
                self.assertEqual((explicit_files, explicit), (hosted_files, hosted_manifest))

    def test_all_reachable_paths_are_checked_before_codegen(self):
        cases = {
            'export-only root': 'fn side() { print(1) } export extern "C" fn entry() { side() }',
            'embedded test root': 'fn side() { print(1) } test "side" { defer side() }',
            'defer record field': """
                type Row { n: usize }
                fn log_row(x: Row) {}
                fn hidden() -> usize { return live_allocations() }
                fn main() { defer log_row(Row {n: hidden()}) }
            """,
            'constant branch': 'fn main() { mut heap = system_allocator() if false { let b = buffer.fill(mut heap, 0, true) } }',
            'short circuit rhs': 'fn main() { assert(true or live_allocations() == 0) }',
            'IO marker alone': 'fn main(host: Host) { with IO = stdio(host) {} }',
            'IO token hidden inside data': 'type R { io: IO } fn main(host: Host) { let r = R {io: stdio(host)} }',
            'nested ownership in inactive variant': """
                type Row { b: Buffer(u8) }
                enum Delivery { Empty, Value([2]Row) }
                fn consume(d: Delivery) {}
                fn main() { consume(Delivery.Empty) }
            """,
            'match arm': """
                enum E { A, B }
                fn get(e: E) { match e { E.A {} E.B { print(2) } } }
                fn main() { get(E.A) }
            """,
        }
        for label, source in cases.items():
            ir = self.checked(source)
            for engine in ENGINES:
                with self.subTest(case=label, engine=engine):
                    with self.assertRaises(Fault) as caught:
                        self.build(engine, ir, self.directory / engine, profile='freestanding')
                    self.assertEqual(caught.exception.diagnostic.code, 'P001')
                    self.assertGreater(caught.exception.diagnostic.token.line, 0)

    def test_an_export_of_a_region_program_cannot_fail(self):
        ir = self.checked('import "base:mem"\nexport extern "C" fn left(base: usize) -> mem.ArenaError!usize {\n    unsafe {\n'
                          '        mut space = try arena_from_address(base, 64)\n        return arena_remaining(mut space)\n    }\n}\n')
        for engine in ENGINES:
            with self.subTest(engine=engine):
                with self.assertRaises(Fault) as caught:
                    self.build(engine, ir, self.directory / engine, profile='freestanding')
                self.assertEqual(caught.exception.diagnostic.code, 'P001')
                self.assertIn('external results that can fail are unavailable', caught.exception.diagnostic.message)

    def test_unknown_intrinsic_in_concrete_ir_fails_closed(self):
        ir = self.checked('fn main() { assert(true) }')
        # Model a future intrinsic that passes ordinary checking but has no
        # resource policy yet. All backends must see the same policy error.
        call = ir.functions['main'].children[0].children[0]
        self.assertEqual(ir.call_parts(call)[0], 'assert')
        call.children[0].value = call.attrs['callee'] = 'future_intrinsic'
        for engine in ENGINES:
            with self.subTest(engine=engine):
                with self.assertRaises(Fault) as caught:
                    self.build(engine, ir, self.directory / engine, profile='freestanding')
                self.assertEqual(caught.exception.diagnostic.code, 'P001')

    def test_artifact_rejection_preserves_previous_verified_build(self):
        first = self.checked('export extern "C" fn original() -> i32 { return 12 }')
        next_ir = self.checked('export fn replacement() -> i32 { return 99 }')
        for engine in ENGINES:
            with self.subTest(engine=engine):
                out = self.directory / engine
                files, _ = self.build(engine, first, out, profile='freestanding')
                before = {path: path.read_bytes() for path in files}
                verifier = ('crank_lang.backends.direct_wasm.direct_wasm' if engine == 'direct' else 'crank_lang.backends.c.backend') + '.verify_freestanding_wasm'
                with patch(verifier, side_effect=ValueError('candidate rejected')) as verify:
                    with self.assertRaisesRegex(ValueError, 'candidate rejected'):
                        self.build(engine, next_ir, out, profile='freestanding')
                    verify.assert_called_once()
                for path, data in before.items():
                    self.assertEqual(path.read_bytes(), data, path.name)
                self.assertEqual(self.inspect(out, [('original', [])]), {'imports': [], 'values': [12]})

    def test_opcode_counter_consumes_passive_data_indices(self):
        module = Module()
        module.declare_memory(1)
        # The index takes two LEB bytes. The following memory index is zero.
        for _ in range(128):
            module.add_data(0, b'x')
        module.set_passive_data(b'y')
        index = module.passive_segment()
        self.assertEqual(index, 128)
        entry = module.declare_function((), None)
        body = const(0, 'i32') * 3 + memory_init(index) + b'\xfc\x09' + uleb(index)
        module.define_function(entry, (), body + const(0, 'i32') + OP['memory.grow'] + b'\x00' + OP['drop'])
        binary = module.encode()
        counts = wasm_opcode_counts(binary)
        self.assertEqual(counts, {0x41: 4, 0xfc: 2, 0x40: 1, 0x1a: 1, 0x0b: 1})
        with self.assertRaisesRegex(ValueError, 'unsupported Wasm memory index'):
            wasm_opcode_counts(binary.replace(memory_init(index), memory_init(index)[:-1] + b'\x01'))
        with self.assertRaisesRegex(ValueError, 'unsupported Wasm 0xfc opcode 8'):
            verify_freestanding_wasm(binary)

    def test_instruction_boundaries_and_unexported_code(self):
        def artifact(*, grow=False, imported=False):
            module = Module()
            if imported:
                module.import_function('test', 'hook', (), None)
            module.declare_memory(1)
            module.add_data(0, b'\x40\x00')  # Same bytes as a grow instruction.
            entry = module.declare_function((), 'i32', 'entry')
            module.define_function(entry, (), OP['block'] + BLOCK_VOID + OP['end'] + const(-64, 'i32'))
            unused = module.declare_function((), None)
            body = const(0, 'i32') + OP['memory.grow'] + b'\x00' + OP['drop'] if grow else b''
            module.define_function(unused, (), body)
            return module.encode()

        self.assertEqual(verify_freestanding_wasm(artifact()), {'imports': 0, 'memory_grow': 0})
        with self.assertRaisesRegex(ValueError, 'memory.grow'):
            verify_freestanding_wasm(artifact(grow=True))
        with self.assertRaisesRegex(ValueError, 'import'):
            verify_freestanding_wasm(artifact(imported=True))

    def test_imported_public_function_is_only_a_root_if_called(self):
        module = self.directory / 'calculations.crk'
        module.write_text('fn implementation() { print(12) }\n'
                          'export fn noisy() { implementation() }\n'
                          'export fn pure(x: i32) -> i32 { return x + 2 }\n'
                          'fn main() { noisy() }\n')
        main = self.directory / 'main.crk'
        for noisy in (False, True):
            main.write_text('import calculations.{noisy,pure}\n'
                            + ('fn main() { noisy() }' if noisy else
                               'export extern "C" fn total(x: i32) -> i32 { return pure(x) }'))
            _, checker, diagnostics, _ = compile_path(main)
            self.assertEqual(diagnostics, [])
            ir = lower(checker)
            for engine in ENGINES:
                out = self.directory / engine
                with self.subTest(engine=engine, noisy=noisy):
                    if noisy:
                        with self.assertRaises(Fault) as caught:
                            self.build(engine, ir, out, profile='freestanding')
                        diagnostic = caught.exception.diagnostic
                        self.assertEqual(diagnostic.code, 'P001')
                        self.assertEqual(Path(diagnostic.token.file), module)
                        self.assertEqual(diagnostic.token.line, 1)
                    else:
                        _, manifest = self.build(engine, ir, out, profile='freestanding')
                        self.assertEqual(set(manifest), {'total'})
                        self.assertEqual(self.inspect(out, [('total', [40])]), {'imports': [], 'values': [42]})
                        proof = json.loads((out / 'module.profile.json').read_text())
                        self.assertEqual(set(proof['roots']), {'total'})
                        self.assertEqual(len(proof['reachable_functions']), 2)
                        self.assertEqual(len(proof['excluded_functions']), 3)

    def test_cli_target_and_api_compatibility(self):
        source = self.directory / 'entry.crk'
        source.write_text('error Error { Failed }\nfn main() -> Error!i32 { return 7 }')
        out = self.directory / 'cli'

        def cli(*args):
            return subprocess.run([sys.executable, ROOT / 'crank', 'build', source, '-o', out,
                                   *args], capture_output=True, text=True, timeout=30)

        for engine in ENGINES:
            with self.subTest(engine=engine):
                run = cli('--target', 'wasm', '--profile', 'freestanding', '--wasm-backend', engine)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(self.inspect(out, [('__run', [])]), {'imports': [], 'values': [7]})
        for target in ('both',):
            with self.subTest(target=target):
                run = cli('--target', target, '--profile', 'freestanding')
                self.assertNotEqual(run.returncode, 0)
                self.assertIn('wasm', run.stderr.lower())
                with self.assertRaises(ValueError):
                    clang_build(self.checked(source.read_text()), out, target=target, profile='freestanding')
        for engine in ENGINES:
            with self.subTest(engine=engine), self.assertRaises(ValueError):
                self.build(engine, self.checked(source.read_text()), out, profile='typo')
