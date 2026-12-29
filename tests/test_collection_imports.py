"""Collection imports, slice 1 (docs/reference/collections.md)."""
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

from tools.checks.conformance import checked
from crank_lang.frontend.frontend import Fault, compile_source
from crank_lang.frontend import modules
from crank_lang.incremental import resolver_freshness as freshness

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/pass/collection-imports.crk'
EXPECTED = ['2', '105', 'true', '63', '42', '1', '1', '0']
REJECTED = {
    'collection-malformed': 'E290', 'collection-selective': 'E290',
    'collection-unknown': 'E291', 'collection-base-membership': 'E292',
    'collection-namespace-conflict': 'E293', 'collection-namespace-shadow': 'E293',
    'collection-namespace-value': 'E294', 'collection-unknown-namespace': 'E294',
    'collection-unknown-member': 'E204', 'collection-core-only-member': 'E204',
    'collection-missing-module': 'E202',
}

QUALIFIED = """import "core:byte_builder" as bytes
import "base:views"
import "base:mem"

error Error { include mem.Error }

fn main() -> Error!void {
    mut heap = system_allocator()
    mut out = try bytes.new(mut heap)
    try bytes.append_byte(mut out, 7)
    try byte_builder.append_slice(mut out, views.take(u8, [3]u8 {7, 8, 9}, 2))
    print(byte_builder.len(mut out))
    return
}
"""
SELECTIVE = """import "core:byte_builder"
import "core:views"
import "base:mem"

error Error { include mem.Error }

fn main() -> Error!void {
    mut heap = system_allocator()
    mut out = try byte_builder.new(mut heap)
    try byte_builder.append_byte(mut out, 7)
    try byte_builder.append_slice(mut out, views.take(u8, [3]u8 {7, 8, 9}, 2))
    print(byte_builder.len(mut out))
    return
}
"""


class CollectionImportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)

    def write(self, name, source):
        path = self.folder / name
        path.write_text(source)
        return path

    def test_four_backends_agree_on_the_fixture(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            run = subprocess.run(
                [sys.executable, ROOT / 'crank', 'run', FIXTURE, '--backend', backend],
                capture_output=True, text=True, timeout=300)
            self.assertEqual((run.returncode, run.stdout.splitlines()[:len(EXPECTED)]),
                             (0, EXPECTED), (backend, run.stderr))

    def test_reject_fixtures_report_their_stable_codes(self):
        for name, code in REJECTED.items():
            path = ROOT / 'tests/reject' / f'{name}.crk'
            self.assertEqual(path.read_text().splitlines()[0], f'// expect: {code}')
            with self.assertRaises(Fault, msg=name) as caught:
                checked(path)
            self.assertEqual(caught.exception.diagnostic.code, code, name)

    def test_qualified_and_selective_imports_lower_to_the_same_program(self):
        from crank_lang.backends.c.backend import CBackend
        from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
        def emitted(source):
            ir = checked(self.write('main.crk', source))
            return CBackend(ir).generate(), DirectWasmBackend(ir).generate()
        self.assertEqual(emitted(QUALIFIED), emitted(SELECTIVE))

    def test_base_directory_modules_agree_on_four_backends(self):
        fixture = ROOT / 'tests/pass/base-collection-imports.crk'
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            run = subprocess.run(
                [sys.executable, ROOT / 'crank', 'run', fixture, '--backend', backend],
                capture_output=True, text=True, timeout=300)
            self.assertEqual((run.returncode, run.stdout.splitlines()[:7]),
                             (0, ['1', '3', '2', '2', '1', '7', '7']), (backend, run.stderr))

    def test_nested_namespace_lookup_preserves_shadow_diagnostic_order(self):
        self.write('helper.crk', 'pub fn leaf() -> i32 { return 1 }\n')
        source = textwrap.dedent('''\
            import helper.{leaf}
            import "base:mem"
            type Report { failure: mem.Error }
            fn main() {
                if true {
                    let reply = Report { failure: mem.Missing }
                } else {
                    let leaf = 1
                }
            }
        ''')
        unshadowed = source.replace('let leaf =', 'let value =')
        for program, code, message, token, line in (
                (source, 'E205', 'Local name leaf shadows a module symbol', 'leaf', 8),
                (unshadowed, 'E204', 'Missing is not exported by base:mem', 'Missing', 6)):
            with self.subTest(code=code):
                path = self.write('main.crk', program)
                with self.assertRaises(Fault) as caught:
                    modules.ModuleLoader().discover(path)
                diagnostic = caught.exception.diagnostic
                self.assertEqual((diagnostic.code, diagnostic.message), (code, message))
                self.assertEqual((diagnostic.token.file, diagnostic.token.text, diagnostic.token.line),
                                 (str(path.resolve()), token, line))
        checked(self.write('main.crk', unshadowed.replace('mem.Missing', 'mem.Error.OutOfMemory')))

    def test_a_text_imports_only_bundled_modules(self):
        body = 'fn main() -> mem.Error!void { fail mem.Error.OutOfMemory }'
        self.assertEqual(compile_source('import "base:mem"\n' + body)[3], [])
        for spelled in ('model.{x}', 'examples.model.{x}', '"project:examples/model"'):
            with self.subTest(spelled=spelled):
                self.assertEqual([d.code for d in compile_source(f'import {spelled}\nfn main() {{}}')[3]], ['E203'])

    def test_a_bundled_module_has_no_selective_import(self):
        for old, new in (('base.atomic.{cell}', 'import "base:atomic"'), ('core.text.{Text,len}', 'import "core:text"')):
            with self.assertRaises(Fault) as caught:
                checked(self.write('main.crk', f'import {old}\nfn main() {{}}\n'))
            self.assertEqual(caught.exception.diagnostic.code, 'E203')
            self.assertIn(new, caught.exception.diagnostic.message)

    def test_every_file_in_base_is_a_base_module(self):
        files = {path.stem for path in (ROOT / 'base').glob('*.crk')}
        self.assertEqual(files, modules.BASE_DIRECTORY_MODULES)

    def test_base_membership_hint_names_only_modules_that_exist(self):
        for name, hint in (('io', 'import "core:io"'), ('nothing', 'it has atomic, c, cleanup')):
            with self.assertRaises(Fault) as caught:
                checked(self.write('main.crk', f'import "base:{name}"\nfn main() {{}}\n'))
            self.assertEqual(caught.exception.diagnostic.code, 'E292')
            self.assertIn(hint, caught.exception.diagnostic.hint)
            self.assertEqual('core:' in caught.exception.diagnostic.hint, name == 'io')

    def test_base_and_core_name_one_module(self):
        path = self.write('main.crk', 'import "base:pool"\nimport "core:pool" as hosted\nfn main() {}\n')
        loader = modules.ModuleLoader()
        loader.discover(path)
        self.assertEqual([p.name for p in loader.modules], ['main.crk', 'pool.crk', 'mem.crk'])

    def test_collection_import_ignores_a_local_file(self):
        (self.folder / 'core').mkdir()
        self.write('core/byte_builder.crk', 'export fn new(n: usize) -> i32 { return 0 }\n')
        entry = self.write('main.crk', QUALIFIED)
        record = freshness.capture_resolution(entry)
        self.assertEqual([(i.module, i.symbols) for i in record.imports],
                         [('core:byte_builder', ()), ('base:mem', ()), ('base:views', ()), ('base:iter', ()), ('base:mem', ())])
        # Only the files for single targets are probed: one of them would change the choice.
        self.assertEqual([(Path(p.path).name, p.is_file) for p in record.imports[0].probes],
                         [('byte_builder.native.crk', False), ('byte_builder.wasm.crk', False)])
        self.assertFalse(any(Path(p.path).is_relative_to(self.folder) for i in record.imports for p in i.probes))
        self.assertEqual(Path(record.imports[0].resolved_path),
                         (modules.BUNDLED_CORE / 'byte_builder.crk').resolve())
        record.revalidate()
        checked(entry)

    def test_semantic_session_reuses_a_collection_import_program(self):
        self.write('main.crk', QUALIFIED)
        client = self.write('client.py', textwrap.dedent('''
            from pathlib import Path
            from crank_lang.incremental.semantic_session import SemanticSession
            from tools.bench.benchmark_semantic_session import canonical_ir_sha256
            from tools.checks.conformance import checked
            entry = Path(__file__).parent / 'main.crk'
            session = SemanticSession(max_entries=2)
            fresh = canonical_ir_sha256(checked(entry))
            assert canonical_ir_sha256(session.compile(entry)) == fresh
            assert canonical_ir_sha256(session.compile(entry)) == fresh
            assert (session.hits, session.misses) == (1, 1), (session.hits, session.misses)
        '''))
        run = subprocess.run([sys.executable, '-I', '-S', str(ROOT / 'crank_lang/incremental/compiler_bootstrap.py'), str(client)],
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)


if __name__ == '__main__':
    unittest.main()
