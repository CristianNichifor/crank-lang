"""Collection imports, slice 2 (docs/reference/collections.md): named roots, qualified
enums, records and type operands, pub and pub(package), E806."""
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

from tools.checks.conformance import checked
from crank_lang.frontend.frontend import Fault
from crank_lang.frontend import modules

ROOT = Path(__file__).resolve().parents[1]

SHAPES = """pub enum Shape { Circle(i32), Square(i32), Empty }
pub enum Maybe(comptime T: Type) { Some(T), None }
pub type Point { x: i32, y: i32 }
pub type Pair(comptime T: Type) { first: T, second: T }
pub(package) type Hidden { value: i32 }
pub(package) fn helper() -> i32 { return 7 }
pub fn via_helper() -> i32 { return helper() }
pub fn area(shape: Shape) -> i32 {
    match shape {
        Shape.Circle(r) { return r * r * 3 }
        Shape.Square(w) { return w * w }
        Shape.Empty { return 0 }
    }
}
"""
MAIN = """import "geo:shapes"
import "geo:nested/inner"
fn pick(comptime T: Type, a: T, b: T) -> T { return a }
fn side(shape: shapes.Shape) -> i32 {
    match shape {
        shapes.Shape.Circle(r) { return r }
        shapes.Shape.Square(w) { return w }
        shapes.Shape.Empty { return 0 }
    }
}
fn main() -> !void {
    print(shapes.area(shapes.Shape.Circle(2)))
    print(side(shapes.Shape.Square(5)))
    print(side(shapes.Shape.Empty()))
    let point = shapes.Point { x: 3, y: 4 }
    print(point.x + point.y)
    let pair = shapes.Pair(i32) { first: 5, second: 6 }
    print(pair.first + pair.second)
    let maybe = shapes.Maybe(shapes.Point).Some(point)
    match maybe {
        shapes.Maybe(shapes.Point).Some(found) { print(found.y) }
        shapes.Maybe(shapes.Point).None { print(0) }
    }
    print(pick(shapes.Point, point, point).x)
    print(pick(shapes.Pair(i32), pair, pair).second)
    print(shapes.via_helper())
    print(inner.through_package())
    return
}
"""
INNER = """import "geo:shapes"
pub fn through_package() -> i32 { return shapes.helper() + 1 }
"""
EXPECTED = ['12', '5', '0', '7', '11', '4', '3', '6', '7', '8']


class CollectionRootTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name).resolve()
        self.addCleanup(modules.set_cli_collections, [])
        self.write('packages/shapes.crk', SHAPES)
        self.write('packages/nested/inner.crk', INNER)
        self.entry = self.write('app/src/main.crk', MAIN)

    def write(self, name, source):
        path = self.folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
        return path

    def run_cli(self, *arguments, entry=None):
        return subprocess.run([sys.executable, ROOT / 'crank', *arguments[:1], entry or self.entry, *arguments[1:]],
                              capture_output=True, text=True, timeout=300)

    def code(self, entry):
        with self.assertRaises(Fault) as caught:
            checked(entry)
        return caught.exception.diagnostic.code, caught.exception.diagnostic.message

    def test_four_backends_agree_with_a_cli_root(self):
        for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
            run = self.run_cli('run', '--backend', backend, '--collection', f'geo={self.folder / "packages"}')
            self.assertEqual((run.returncode, run.stdout.splitlines()), (0, EXPECTED), (backend, run.stderr))

    def test_config_is_found_above_the_entry_and_the_cli_overrides_it(self):
        self.write('app/crank.toml', '[collections]\ngeo = "../packages"\n')
        run = self.run_cli('run')
        self.assertEqual((run.returncode, run.stdout.splitlines()), (0, EXPECTED), run.stderr)
        self.write('other/shapes.crk', 'pub fn area(n: i32) -> i32 { return n }\n')
        entry = self.write('app/src/small.crk', 'import "geo:shapes"\nfn main() { print(shapes.area(41)) }\n')
        run = self.run_cli('run', '--collection', f'geo={self.folder / "other"}', entry=entry)
        self.assertEqual((run.returncode, run.stdout.splitlines()), (0, ['41']), run.stderr)

    def test_without_a_table_the_collection_is_unknown(self):
        self.assertEqual(self.code(self.entry)[0], 'E291')

    def test_invalid_tables_are_e296(self):
        for table, expected in (
                ('core = "../packages"', 'cannot be rebound'),
                ('geo = "../missing"', 'not a directory'),
                ('geo = "../packages"\nagain = "../packages"', 'same directory'),
                ('geo = 3', 'directory strings')):
            self.write('app/crank.toml', f'[collections]\n{table}\n')
            code, message = self.code(self.entry)
            self.assertEqual(code, 'E296', table)
            self.assertIn(expected, message)
        with self.assertRaises(ValueError):
            modules.set_cli_collections(['vendor=' + str(self.folder)])
        with self.assertRaises(ValueError):
            modules.set_cli_collections(['geo'])

    def test_pub_package_stops_at_the_package_directory(self):
        self.write('app/crank.toml', '[collections]\ngeo = "../packages"\n')
        for body in ('fn main() { print(shapes.helper()) }', 'fn main() { let h = shapes.Hidden { value: 1 } }',
                     'fn take(h: shapes.Hidden) {}\nfn main() {}'):
            entry = self.write('app/src/outside.crk', f'import "geo:shapes"\n{body}\n')
            code, message = self.code(entry)
            self.assertEqual(code, 'E204', body)
            self.assertIn('only to modules in its package', message)
        entry = self.write('app/src/scope.crk', 'pub(core) fn f() {}\nfn main() {}\n')
        self.assertEqual(self.code(entry), ('E002', 'The only pub scope is pub(package)'))

    def test_pub_and_export_lower_to_the_same_program(self):
        from crank_lang.backends.c.backend import CBackend
        from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
        self.write('app/crank.toml', '[collections]\ngeo = "../packages"\n')
        def emitted():
            ir = checked(self.entry)
            return CBackend(ir).generate(), DirectWasmBackend(ir).generate()
        with_pub = emitted()
        self.write('packages/shapes.crk', SHAPES.replace('pub(package) type', 'pub type')
                   .replace('pub(package) fn', 'pub fn').replace('pub ', 'export '))
        self.write('packages/nested/inner.crk', INNER.replace('pub ', 'export '))
        self.assertEqual(emitted(), with_pub)

    def test_selective_core_imports_are_deprecated_with_e297(self):
        entry = self.write('legacy.crk', 'import core.utf8.{validate}\nimport "core:text"\n'
                           'fn main() -> !void { try validate([1]u8 {65})\n return }\n')
        loader = modules.ModuleLoader()
        loader.discover(entry)
        warning, = loader.deprecations()
        self.assertEqual((warning.code, warning.token.line), ('E806', 1))
        self.assertIn('import "core:utf8"', warning.hint)
        self.assertIn('utf8.validate', warning.hint)
        default = self.run_cli('check', entry=entry)
        self.assertEqual((default.returncode, default.stderr.count('E806')), (0, 1), default.stderr)
        quiet = self.run_cli('check', '--no-deprecations', entry=entry)
        self.assertEqual((quiet.returncode, 'E806' in quiet.stderr), (0, False), quiet.stderr)

    def test_semantic_session_hits_after_a_named_root_moves(self):
        self.write('app/crank.toml', '[collections]\ngeo = "../packages"\n')
        self.write('moved/shapes.crk', SHAPES)
        self.write('moved/nested/inner.crk', INNER)
        client = self.write('client.py', textwrap.dedent('''
            from pathlib import Path
            from crank_lang.incremental.semantic_session import SemanticSession
            from tools.bench.benchmark_semantic_session import canonical_ir_sha256
            folder = Path(__file__).parent
            entry = folder / 'app/src/main.crk'
            session = SemanticSession(max_entries=4)
            first = canonical_ir_sha256(session.compile(entry))
            assert canonical_ir_sha256(session.compile(entry)) == first
            assert (session.hits, session.misses) == (1, 1), (session.hits, session.misses)
            import json
            from tools.checks.conformance import checked
            spelled = lambda ir: json.dumps(ir.dump(), sort_keys=True, default=str)
            (folder / 'app/crank.toml').write_text('[collections]\\ngeo = "../moved"\\n')
            moved = session.compile(entry)
            assert (session.hits, session.misses) == (2, 1), (session.hits, session.misses)
            assert str(folder / 'moved') in spelled(moved) and str(folder / 'packages') not in spelled(moved)
            assert spelled(moved) == spelled(checked(entry))
            assert spelled(session.compile(entry)) == spelled(moved)
            assert (session.hits, session.misses) == (3, 1), (session.hits, session.misses)
            (folder / 'moved/shapes.crk').write_text((folder / 'moved/shapes.crk').read_text() + '\\n')
            session.compile(entry)
            assert (session.hits, session.misses) == (3, 2), (session.hits, session.misses)
            # A source that spells the path of a module under a named root pins the snapshot.
            import shutil
            shutil.copytree(folder / 'moved', folder / 'third')
            pinned = folder / 'app/src/pinned.crk'
            pinned.write_text('import "geo:shapes"\\nfn main() -> i32 {\\n    let spelled_path = "'
                              + str(folder / 'moved/shapes.crk') + '"\\n    return shapes.via_helper()\\n}\\n')
            session.compile(pinned)
            session.compile(pinned)
            assert (session.hits, session.misses) == (4, 3), (session.hits, session.misses)
            (folder / 'app/crank.toml').write_text('[collections]\\ngeo = "../third"\\n')
            session.compile(pinned)
            assert (session.hits, session.misses) == (4, 4), (session.hits, session.misses)
            session.compile(entry)
            assert (session.hits, session.misses) == (5, 4), (session.hits, session.misses)
            plain = folder / 'plain.crk'
            plain.write_text('import "core:text"\\nfn main() {}\\n')
            session.compile(plain)
            assert session._manifests[str(plain)].collections == ()
            assert session._manifests[str(entry)].collections == (
                ('geo', str(folder / 'third')), ('project', str(folder / 'app')))
        '''))
        run = subprocess.run([sys.executable, '-I', '-S', str(ROOT / 'crank_lang/incremental/semantic_session.py'), str(client)],
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)


if __name__ == '__main__':
    unittest.main()
