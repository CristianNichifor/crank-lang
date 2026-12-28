"""Independent contract checks for the native scalar C boundary.

Object symbols establish linkage, not the truth of an author's C signature.
Fixtures are trusted process-wide native inputs, compiled without sanitizers.
"""
import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import CBackend, build
from crank_lang.backends.c.native_build import host_target
from crank_lang.tooling.child_process import no_core_dump
from crank_lang.tooling.run_tests import native_trap_status
from crank_lang.frontend.frontend import Fault
from crank_lang.ir.ir import lower
from crank_lang.ir.ir_verify import IRInvariantError, verify_ir
from crank_lang.frontend.modules import compile_path


ROOT = Path(__file__).resolve().parents[1]
HANDLES = ROOT / 'tests/native-c-interop/handles'
CLANG = shutil.which('clang')
WINDOWS = sys.platform == 'win32'
FOREIGN = 'extern "C" fn foreign_value(x:i32)->i32;\n'
DECL = 'import "base:mem"\nerror Error { include mem.Error }\n' + FOREIGN


def windows_asan_directory(compiler):
    def query(option):
        return subprocess.run([compiler, option], capture_output=True, text=True,
                              check=True, timeout=15).stdout.strip()

    triple = query('-dumpmachine')
    arch = triple.split('-')[0]
    dll = f'clang_rt.asan_dynamic-{arch}.dll'
    selected = Path(query('-print-file-name=' + dll))
    if selected.is_absolute() and selected.is_file():
        return selected.parent

    # Clang 20 can report a target-specific runtime directory even when
    # the installed DLLs are in the shared lib/windows resource folder.
    resource = Path(query('-print-resource-dir'))
    runtime = Path(query('--print-runtime-dir'))
    folders = [runtime, resource / 'lib' / triple, resource / 'lib' / 'windows',
               resource / 'bin', Path(compiler).parent]
    for folder in folders:
        if folder.is_absolute() and (folder / dll).is_file():
            return folder
    # Per-target packages can omit the architecture suffix.
    for folder in (runtime, resource / 'lib' / triple):
        if folder.is_absolute() and (folder / 'clang_rt.asan_dynamic.dll').is_file():
            return folder
    raise RuntimeError(f'Missing {dll} for {compiler} in {folders}')


def sanitizer_environment(compiler, *, windows):
    # This focused unit exercises ASan/UBSan linkage. The conformance gate
    # separately requires leak detection outside ptrace on supported hosts.
    env = {**os.environ, 'ASAN_OPTIONS': 'detect_leaks=0:halt_on_error=1',
           'UBSAN_OPTIONS': 'halt_on_error=1'}
    if windows:
        # Windows links ASan dynamically. The install's runtime folder may
        # be separate from clang.exe, which is the only folder CI adds to PATH.
        env['PATH'] = os.pathsep.join([str(windows_asan_directory(compiler)), env.get('PATH', '')])
    return env


class SanitizerEnvironmentTests(unittest.TestCase):
    def test_windows_uses_the_linking_compilers_runtime_only_for_the_guest(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / 'Program Files' / 'LLVM'
        compiler = str(root / 'bin' / 'clang.exe')
        resource = root / 'lib' / 'clang' / '20'
        triple = 'x86_64-pc-windows-msvc'
        dll = 'clang_rt.asan_dynamic-x86_64.dll'
        target = resource / 'lib' / triple
        shared = resource / 'lib' / 'windows'
        shared.mkdir(parents=True)
        replies = {'-dumpmachine': triple, '-print-file-name=' + dll: dll,
                   '-print-resource-dir': resource, '--print-runtime-dir': target}

        def query(command, **kwargs):
            self.assertEqual(command[0], compiler)
            return subprocess.CompletedProcess(command, 0, str(replies[command[1]]) + '\r\n')

        with patch.dict(os.environ, PATH='original'), patch('subprocess.run', side_effect=query):
            (shared / 'clang_rt.asan_dynamic-aarch64.dll').touch()
            with self.assertRaisesRegex(RuntimeError, 'Missing clang_rt'):
                sanitizer_environment(compiler, windows=True)
            (shared / dll).touch()
            env = sanitizer_environment(compiler, windows=True)
            self.assertEqual(env['PATH'], str(shared) + os.pathsep + 'original')
            self.assertEqual(os.environ['PATH'], 'original')
            self.assertEqual(env['ASAN_OPTIONS'], 'detect_leaks=0:halt_on_error=1')
            self.assertEqual(env['UBSAN_OPTIONS'], 'halt_on_error=1')
            target.mkdir()
            (target / dll).touch()
            self.assertEqual(windows_asan_directory(compiler), target)
            replies['-print-file-name=' + dll] = shared / dll
            self.assertEqual(windows_asan_directory(compiler), shared)


class ScalarCTestCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.output = self.root / 'out'

    def compile(self, source):
        path = self.root / 'main.crk'
        path.write_text(source)
        _, checker, diagnostics, _ = compile_path(path)
        if diagnostics:
            d = diagnostics[0]
            raise Fault(d.code, d.message, d.token, d.hint)
        return lower(checker)

    def reject(self, source, message=None, code=None):
        with self.assertRaises(Fault, msg=source) as caught:
            self.compile(source)
        if message:
            self.assertRegex(caught.exception.diagnostic.message, message)
        if code:
            self.assertEqual(caught.exception.diagnostic.code, code)
        return caught.exception.diagnostic

    def snapshot(self):
        if not self.output.exists():
            return None
        return {str(p.relative_to(self.output)): p.read_bytes() if p.is_file() else None
                for p in self.output.rglob('*')}


class ScalarCContractTests(ScalarCTestCase):
    def test_child_loan_and_consuming_close_across_modules(self):
        shutil.copy(HANDLES / 'writer.crk', self.root)
        caller = (HANDLES / 'main.crk').read_text()
        self.compile(caller)
        call = 'try write(mut entry, value)'
        self.assertEqual(caller.count(call), 1)
        for statement, code in (
            ('let moved = move archive', 'E715'),
            ('try finish(move entry)', 'E160'),
            ('let exposed = entry.raw', 'E206'),
        ):
            with self.subTest(statement=statement):
                self.reject(caller.replace(call, statement + '\n    ' + call), code=code)

    def test_unsafe_remains_contextual_for_ordinary_identifiers(self):
        from crank_lang.interpreter.runtime import Interpreter
        ir = self.compile('fn unsafe(x:i32)->i32 {return x+1}'
                          'fn main()->i32 {return unsafe(2)}')
        self.assertEqual(Interpreter(ir).run('main'), 3)
        local = self.compile('fn main()->i32 {let unsafe=3 return unsafe}')
        self.assertEqual(Interpreter(local).run('main'), 3)
        source, _ = CBackend(ir).generate()
        self.assertNotIn('uni_foreign_depth', source)
        self.assertNotIn('foreign_functions', ir.dump())

    def test_foreign_calls_require_lexical_unsafe_in_each_function(self):
        for body in (
            'fn main()->i32 {return foreign_value(1)}',
            'fn helper()->i32 {return foreign_value(1)} '
            'fn main()->i32 {unsafe {return helper()}}',
            'fn helper(comptime T:Type,x:T)->i32 {return foreign_value(x)} '
            'fn main()->i32 {unsafe {return helper(i32,1)}}',
            'fn main()->i32 {unsafe {let n=1} return foreign_value(1)}',
        ):
            with self.subTest(body=body):
                self.reject(DECL + body, '[Uu]nsafe')
        self.compile(DECL + 'fn main()->i32 {unsafe {unsafe {return foreign_value(1)}}}')

    def test_only_c_values_cross_the_boundary(self):
        for ty in ('void', 'str', 'Buffer(u8)', '[]bool', '[]str', '[2]u8', 'ref i32', 'mut i32', 'Error!i32'):
            with self.subTest(parameter=ty):
                self.reject(f'extern "C" fn bad(x:{ty})->void;\nfn main() {{}}', code='E210')
        for ty in ('[2]u8', 'str', 'Buffer(u8)', '[]u8', 'Error!i32'):
            with self.subTest(result=ty):
                self.reject(f'error Error {{ Failed }}\nextern "C" fn bad()->{ty};\nfn main() {{}}', code='E210')
        for declaration in (
            'extern "C" fn bad(comptime T:Type,x:T)->i32',
            'extern "C" fn bad(x:i32)->i32 using IO',
            'extern "Rust" fn bad(x:i32)->i32',
            'extern "C" fn main()->i32',
            'extern "C" fn uni_trap()->void',
            'extern "C" fn u_function_0()->void',
        ):
            with self.subTest(declaration=declaration):
                self.reject(declaration + ';\nfn probe() {}')
        self.reject(DECL + 'fn main() {let callback=foreign_value}')

    def test_unsafe_keeps_owner_moves_and_local_lifetimes_checked(self):
        self.reject('''import "base:mem"
error Error { include mem.Error }
fn consume(b:Buffer(u8)) {} fn main()->Error!void {
            mut heap = system_allocator()
            let b=try buffer(u8,mut heap,1)
            unsafe {consume(move b)}
            print(b.len)
        }''')
        self.reject('''import "base:mem"
error Error { include mem.Error }
fn visit(s:mut []u8)->Error!void {
            mut heap = system_allocator()
            unsafe {let local=try buffer.fill(mut heap,2,3 as u8) s=local}
            assert_equal(s[0],3) return
        }''', '[Ll]ifetime|[Oo]utlive|[Ee]xpir|[Bb]orrow|[Ss]torage')
        self.reject('''fn main() {
            unsafe {let hidden=7}
            print(hidden)
        }''')

    def test_ir_verifier_checks_scope_instead_of_trusting_call_metadata(self):
        ir = self.compile(DECL + 'fn main()->i32 {unsafe {return foreign_value(1)}}')
        malformed = copy.deepcopy(ir)
        scope = malformed.functions['main'].children[0]
        self.assertEqual(scope.kind, 'unsafe')
        malformed.functions['main'].children = scope.attrs['body']
        call = malformed.functions['main'].children[0].children[0]
        call.attrs['unsafe_authorized'] = True
        with self.assertRaises(IRInvariantError):
            verify_ir(malformed)

    def test_module_visibility_does_not_create_guest_export_adapter(self):
        (self.root / 'dep.crk').write_text('export ' + FOREIGN)
        ir = self.compile('import dep.{foreign_value}\n'
                          'fn main()->i32 {unsafe {return foreign_value(3)}}')
        self.assertEqual(len(ir.foreign_functions), 1)
        foreign = next(iter(ir.foreign_functions.values()))
        self.assertEqual(foreign.attrs['c_symbol'], 'foreign_value')
        self.assertNotEqual(foreign.value, 'foreign_value')
        self.assertNotIn(foreign.value, ir.functions)
        self.assertNotIn('foreign_value', ir.exports)
        _, manifest = CBackend(ir).generate()
        self.assertNotIn('foreign_value', manifest)
        (self.root / 'dep.crk').write_text(FOREIGN)
        self.reject('import dep.{foreign_value}\nfn main() {}')

    def test_conflicting_c_signatures_across_modules_reject(self):
        (self.root / 'first.crk').write_text(DECL +
            'export extern "C" fn first()->i32 {unsafe {return foreign_value(1)}}')
        (self.root / 'second.crk').write_text(
            'extern "C" fn foreign_value(x:i64)->i32;'
            'export extern "C" fn second()->i32 {unsafe {return foreign_value(2)}}')
        diagnostic = self.reject('''import first.{first}
            import second.{second}
            fn main()->i32 {return first()+second()}''', 'Conflicting', 'E210')
        self.assertIn('first.crk', diagnostic.hint)
        self.assertIn('second.crk', diagnostic.token.file)

    def test_conflicting_c_slice_write_qualifiers_across_modules_reject(self):
        (self.root / 'readonly.crk').write_text(
            'extern "C" fn exchange(bytes:[]u8)->void; '
            'export fn read()->i32 {unsafe {exchange([1]u8{0}) return 0}}')
        (self.root / 'mutable.crk').write_text(
            'extern "C" fn exchange(bytes:mut []u8)->void; '
            'export fn write()->i32 {mut b=[1]u8{0} unsafe {exchange(mut b) return 0}}')
        diagnostic = self.reject('''import readonly.{read}
            import mutable.{write}
            fn main()->i32 {return read()+write()}''', 'Conflicting', 'E210')
        self.assertIn('readonly.crk', diagnostic.hint)
        self.assertIn('mutable.crk', diagnostic.token.file)

    def test_foreign_unknown_effect_propagates_through_safe_generic_and_recursive_helpers(self):
        from tools.bench.benchmark_borrowing import audit_read_kernel
        from crank_lang.backends.shared.resource_profile import prepare_freestanding
        ir = self.compile(DECL + '''
            fn wrap(comptime T:Type,x:T)->i32 {unsafe {return foreign_value(1)}}
            fn recur(n:i32)->i32 {if n==0 {return wrap(i32,1)} return recur(n-1)}
            export extern "C" fn probe()->i32 {return recur(2)}
            fn main()->i32 {return probe()}
        ''')
        for fn in ir.functions.values():
            self.assertTrue(fn.attrs['allocator_effects']['unknown_foreign'], fn.value)
        with self.assertRaisesRegex(ValueError, '[Ff]oreign'):
            audit_read_kernel(ir, 'probe')
        with self.assertRaises(Fault):
            prepare_freestanding(ir)

    def test_unsafe_keeps_fixed_backing_loan_checks_on_try_error_edges(self):
        raw = '[64]u8{' + ','.join(['0'] * 64) + '}'
        self.reject('import "base:mem"\nerror Error { include mem.ArenaError, include mem.Error }\nfn work()->Error!void {mut raw=' + raw + '''
            unsafe {
                defer print(raw[0])
                mut a=try arena_from_slice(mut raw)
                let b=try buffer.reserve(u8,mut a,1)
                print(b.len)
            }
            return
        }''')

    def test_unsupported_engines_reject_before_output_or_toolchain_lookup(self):
        from crank_lang.backends.direct_wasm.direct_wasm import build as direct_build
        from crank_lang.interpreter.runtime import Interpreter
        # An unused declaration is native-only; a plain unsafe block is not.
        for source in (DECL + 'fn main() {}',):
            ir = self.compile(source)
            for existing in (False, True):
                if existing:
                    self.output.mkdir(exist_ok=True)
                    (self.output / 'sentinel').write_bytes(b'preserve me')
                before = self.snapshot()
                for action in (lambda: Interpreter(ir),
                               lambda: direct_build(ir, self.output),
                               lambda: build(ir, self.output, target='wasm'),
                               lambda: build(ir, self.output, target='both')):
                    with self.subTest(source=source, existing=existing, action=action):
                        with patch('crank_lang.backends.c.backend.shutil.which', return_value=None):
                            with self.assertRaisesRegex((Fault, ValueError), '[Nn]ative|[Ff]oreign|[Uu]nsafe'):
                                action()
                        self.assertEqual(self.snapshot(), before)

    def test_cli_unsupported_targets_fail_without_clang_and_preserve_output(self):
        source = self.root / 'input.crk'
        source.write_text(DECL + 'fn main() {}')
        self.output.mkdir()
        (self.output / 'sentinel').write_bytes(b'preserve me')
        before = self.snapshot()
        for args in (['run', source],
                     ['build', source, '--target', 'both'],
                     ['build', source, '--target', 'wasm'],
                     ['build', source, '--target', 'wasm', '--wasm-backend', 'direct']):
            if args[0] == 'build':
                args = [*args, '-o', self.output]
            with self.subTest(args=args):
                result = subprocess.run([sys.executable, ROOT / 'crank', *args],
                    capture_output=True, text=True, timeout=15, env={**os.environ, 'PATH': ''})
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn('E212', result.stderr)
                self.assertNotIn('clang is required', result.stderr)
                self.assertEqual(self.snapshot(), before)


@unittest.skipUnless(CLANG, 'Clang required for native C interop')
class NativeScalarCTests(ScalarCTestCase):
    def object(self, source, name='fixture'):
        path = self.root / (name + '.c')
        path.write_text('#include <stdint.h>\n#include <math.h>\n' + source)
        obj = self.root / (name + '.o')
        subprocess.run([CLANG, '-std=c11', *([] if WINDOWS else ['-fPIC']), '-c', path, '-o', obj],
                       check=True, capture_output=True, timeout=30)
        return obj

    def native(self, source, objects=(), **options):
        ir = self.compile(source)
        with patch('crank_lang.backends.c.native_build.run', wraps=subprocess.run) as compiler:
            build(ir, self.output, target='native', foreign_objects=objects, **options)
        self.commands = [c.args[0] for c in compiler.call_args_list]
        return ir

    def execute(self, expected=0, stdout=''):
        result = subprocess.run([self.output / host_target().program_name], capture_output=True,
                                text=True, timeout=10)
        self.assertEqual((result.returncode, result.stdout), (expected, stdout), result.stderr)
        return result

    def test_child_closes_once_before_parent_even_on_failed_flush(self):
        shutil.copy(HANDLES / 'writer.crk', self.root)
        obj = self.object((HANDLES / 'archive.c').read_text())
        for optimize in (False, True):
            with self.subTest(optimize=optimize):
                self.native((HANDLES / 'main.crk').read_text(), [obj], optimize=optimize)
                self.execute()

    def test_all_scalar_abis_and_void_return_in_exe_and_shared(self):
        obj = self.object('''
            int32_t c_i32(int32_t x) {return x;}
            uint32_t c_u32(uint32_t x) {return x;}
            int64_t c_i64(int64_t x) {return x;}
            uint64_t c_u64(uint64_t x) {return x;}
            float c_f32(float x) {return x;}
            double c_f64(double x) {return x;}
            int32_t negative_zero(double x) {return x == 0 && signbit(x);}
            static int32_t count;
            void tick(void) {count++;}
            int32_t ticks(void) {return count;}
        ''')
        source = '''extern "C" fn c_i32(x:i32)->i32;
            extern "C" fn c_u32(x:u32)->u32;
            extern "C" fn c_i64(x:i64)->i64;
            extern "C" fn c_u64(x:u64)->u64;
            extern "C" fn c_f32(x:f32)->f32;
            extern "C" fn c_f64(x:f64)->f64;
            extern "C" fn negative_zero(x:f64)->i32;
            extern "C" fn tick()->void;
            extern "C" fn ticks()->i32;
            export extern "C" fn probe()->i32 {unsafe {
                let signed32:i32=-2147483647
                let unsigned32:u32=4294967295
                let signed64:i64=-9223372036854775807
                let unsigned64:u64=18446744073709551615
                assert_equal(c_i32(signed32),signed32)
                assert_equal(c_u32(unsigned32),unsigned32)
                assert_equal(c_i64(signed64),signed64)
                assert_equal(c_u64(unsigned64),unsigned64)
                assert_equal(c_f32(1.25 as f32),1.25 as f32)
                assert_equal(c_f64(-17.5),-17.5)
                assert_equal(negative_zero(-0.0),1)
                tick() assert_equal(ticks(),1)
                return 0
            }}
            fn main()->i32 {return probe()}
        '''
        for optimize in (False, True):
            with self.subTest(optimize=optimize):
                self.native(source, [obj], optimize=optimize)
                self.execute()
                result = subprocess.run([sys.executable, '-c',
                    'from crank_lang.backends.c.backend import native_call; import sys; assert native_call(sys.argv[1],"probe",[])==0',
                    str(self.output)], capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_unsafe_scope_cleanup_return_try_break_continue_and_defer(self):
        source = '''import "base:mem"
error Error { include mem.Error, Expected = "expected" }
fn fail_now()->Error!void {fail Error.Expected}
            fn returns()->Error!i32 {
                mut heap = system_allocator()
                let outer=try buffer(u8,mut heap,2)
                defer assert_equal(outer.len,2)
                defer print("outer")
                unsafe {
                    let inner=try buffer(u8,mut heap,3)
                    defer assert_equal(inner.len,3)
                    defer print("inner")
                    return 7
                }
            }
            fn errors()->Error!void {
                mut heap = system_allocator()
                let b=try buffer(u8,mut heap,1)
                defer assert_equal(b.len,1)
                defer print("error outer")
                unsafe {
                    let inner=try buffer(u8,mut heap,2)
                    defer assert_equal(inner.len,2)
                    defer print("error inner")
                    try fail_now()
                }
                return
            }
            fn main()->Error!i32 {
                mut heap = system_allocator()
                assert_equal(try returns(),7)
                assert_equal(live_allocations(),0)
                errors() catch print("caught")
                assert_equal(live_allocations(),0)
                mut i=0
                while i<3 {i+=1 unsafe {
                    let b=try buffer(u8,mut heap,1)
                    defer assert_equal(b.len,1)
                    defer print(i)
                    if i==1 {continue}
                    break
                }}
                assert_equal(live_allocations(),0)
                return 0
            }'''
        self.native(source)
        self.execute(stdout='inner\nouter\nerror inner\nerror outer\ncaught\n1\n2\n')

    def test_unsafe_retains_outer_views_and_releases_fixed_backing_at_scope_exit(self):
        raw = '[96]u8{' + ','.join(['0'] * 96) + '}'
        self.native('import "base:mem"\nerror Error { include mem.ArenaError, include mem.Error }\nfn main()->Error!i32 {mut raw=' + raw + '''
            mut heap=system_allocator()
            let outer=try buffer.fill(mut heap,3,7 as u8)
            let view=view(outer)
            unsafe {
                let shadow=2
                unsafe {let shadow=3 assert_equal(shadow,3)}
                assert_equal(shadow,2)
                mut a=try arena_from_slice(mut raw)
                mut b=try buffer.reserve(u8,mut a,1)
                try buffer.push(mut b,9 as u8)
                assert_equal(b[0],9 as u8)
                defer print("first")
                assert_equal(view[2],7 as u8)
            }
            assert_equal(view[0],7 as u8)
            raw[0]=23 as u8
            assert_equal(raw[0],23 as u8)
            assert_equal(live_allocations(),0)
            print("after") return 0
        }''')
        self.execute(stdout='first\nafter\n')

    def test_operands_are_captured_once_left_to_right_before_foreign_entry(self):
        obj = self.object('''static int32_t calls;
            int32_t combine(int32_t a,int32_t b,int32_t c) {
                calls++; return a*100+b*10+c;
            }
            int32_t invocations(void) {return calls;}
        ''')
        self.native('''error Error { Expected = "expected" }
extern "C" fn combine(a:i32,b:i32,c:i32)->i32;
            extern "C" fn invocations()->i32;
            fn step(n:mut i32)->i32 {n+=1 print(n) return n}
            fn failing(n:mut i32)->Error!i32 {n+=1 print(n) fail Error.Expected}
            fn attempt(n:mut i32)->Error!i32 {unsafe {
                return combine(step(mut n),try failing(mut n),step(mut n))
            }}
            fn main()->i32 {
                mut n=0
                unsafe {assert_equal(combine(step(mut n),step(mut n),step(mut n)),123)}
                assert_equal(attempt(mut n) catch -1,-1)
                assert_equal(n,5)
                unsafe {assert_equal(invocations(),1)}
                return 0
            }''', [obj])
        self.execute(stdout='1\n2\n3\n4\n5\n')

    def test_module_c_symbol_coalescing_and_deferred_calls_use_original_link_name(self):
        obj = self.object('int32_t foreign_value(int32_t x) {return x+11;}')
        for module, name in (('first', 'first'), ('second', 'second')):
            (self.root / (module + '.crk')).write_text(DECL +
                f'export fn {name}()->i32 {{unsafe {{return foreign_value(1)}}}}')
        self.native('''import first.{first}
            import second.{second}
            extern "C" fn foreign_value(x:i32)->i32;
            fn main()->i32 {
                assert_equal(first(),12) assert_equal(second(),12)
                unsafe {defer print(foreign_value(9)) print("inside")}
                print("after") return 0
            }''', [obj])
        self.execute(stdout='inside\n20\nafter\n')
        header = (self.output / 'module.imports.h').read_text()
        self.assertEqual(header.count('foreign_value('), 1)
        # A C fixture can consume the compiler's declared import contract.
        check = self.root / 'against-import-header.c'
        check.write_text('#include "module.imports.h"\n'
                         'int32_t foreign_value(int32_t x) {return x+11;}\n')
        subprocess.run([CLANG, '-std=c11', '-I', self.output, '-fsyntax-only', check],
                       check=True, capture_output=True, timeout=15)

    def test_foreign_reentry_through_public_guest_export_traps(self):
        obj = self.object('extern int32_t probe(void);\n'
                          'int32_t reenter(void) {return probe();}')
        self.native('''extern "C" fn reenter()->i32;
            export extern "C" fn probe()->i32 {unsafe {return reenter()}}
            fn main()->i32 {return probe()}''', [obj])
        result = subprocess.run([self.output / host_target().program_name], capture_output=True,
                                timeout=10, preexec_fn=None if WINDOWS else no_core_dump)
        self.assertTrue(native_trap_status(result.returncode), result)

    def test_invalid_or_missing_object_optin_does_not_create_output(self):
        ir = self.compile(DECL + 'fn main()->i32 {unsafe {return foreign_value(1)}}')
        with self.assertRaisesRegex(ValueError, 'foreign-object'):
            build(ir, self.output, target='native')
        self.assertIsNone(self.snapshot())
        valid = self.object('int32_t foreign_value(int32_t x) {return x;}')
        wrong_machine = bytearray(valid.read_bytes())
        if sys.platform == 'darwin':
            wrong_machine[4:8] = bytes(4)  # Mach-O cputype
        elif WINDOWS:
            wrong_machine[:2] = bytes(2)  # COFF Machine
        else:
            wrong_machine[18:20] = bytes(2)  # ELF e_machine
        invalid = {
            'text.o': b'not ELF',
            'archive.o': b'!<arch>\n',
            'bitcode.o': b'BC\xc0\xde',
            'executable.o': Path(sys.executable).read_bytes(),
            'wrong-machine.o': bytes(wrong_machine),
            'valid-but-wrong-suffix.bc': valid.read_bytes(),
        }
        for name, content in invalid.items():
            path = self.root / name
            path.write_bytes(content)
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    build(ir, self.output, target='native', foreign_objects=[path])
                self.assertIsNone(self.snapshot())

    @unittest.skipUnless(shutil.which('lld-link'), 'requires lld-link')
    def test_foreign_coff_links_preserve_image_and_pdb_across_staging_folders(self):
        from crank_lang.backends.c.backend import _coff_foreign_link_inputs, _link_reusing
        from crank_lang.backends.c.native_build import COFF
        driver = [CLANG, '--target=x86_64-pc-windows-msvc']
        guest, foreign = self.root / 'entry.o', self.root / 'foreign.o'
        for path, code in ((guest, 'int value(void); int entry(void) {return value();}'),
                           (foreign, 'int value(void) {return 7;}')):
            subprocess.run([*driver, '-g', '-x', 'c', '-', '-c', '-o', path],
                           input=code, text=True, check=True, timeout=30)
        artifacts = []
        for name in ('first', 'second longer build'):
            stage = self.root / name
            staged = stage / 'foreign-objects' / 'foreign.o'
            staged.parent.mkdir(parents=True)
            shutil.copyfile(foreign, staged)
            command = [*driver, *COFF.link_options(), '-g', '-Wl,/pdbsourcepath:.',
                       '-Wl,/nodefaultlib,/entry:entry,/subsystem:console',
                       *_coff_foreign_link_inputs([guest], [staged], stage), '-o', COFF.program_name]
            with patch('crank_lang.backends.c.native_build.host_target', return_value=COFF):
                _link_reusing(command, stage, reusable=False, link_cwd=stage)
            artifacts.append(((stage / COFF.program_name).read_bytes(), (stage / 'program.pdb').read_bytes()))
        self.assertEqual(*artifacts)

    def test_link_receipt_records_order_and_exact_immutable_staged_bytes(self):
        obj = self.object('int32_t foreign_value(int32_t x) {return x+11;}')
        other = self.object('int32_t unused(int32_t x) {return x;}', 'other')
        seen = []
        real_run = subprocess.run
        def inspect_link(command, **kwargs):
            if '-o' in command and '-c' not in command and '-###' not in command and any('foreign-objects' in str(a) for a in command):
                staged = [Path(kwargs.get('cwd') or '.') / a for a in command if 'foreign-objects' in str(a)]
                self.assertEqual(len(staged), 2)
                for original, copy_path in zip((obj, other), staged):
                    self.assertNotEqual(original.resolve(), copy_path.resolve())
                    self.assertEqual(original.read_bytes(), copy_path.read_bytes())
                    self.assertEqual(copy_path.stat().st_mode & 0o222, 0)
                    self.assertIn(hashlib.sha256(copy_path.read_bytes()).hexdigest(), copy_path.name)
                seen.append(command)
            return real_run(command, **kwargs)
        with patch('crank_lang.backends.c.compiler_process.run', side_effect=inspect_link):
            self.native(DECL + 'fn main()->i32 {unsafe {return foreign_value(1)}}', [obj, other])
        self.assertEqual(len(seen), 2)
        receipt = json.loads((self.output / 'module.native.json').read_text())
        # The shared and executable links run concurrently, so invocation
        # order is not fixed; the receipt keeps the declared link order.
        self.assertCountEqual(receipt['commands'], seen)
        self.assertIn('-shared', receipt['commands'][0])
        self.assertEqual(Path(receipt['commands'][1][-1]).name, host_target().program_name)
        self.assertEqual([item['resolved_path'] for item in receipt['foreign_objects']],
                         [str(obj.resolve()), str(other.resolve())])
        self.assertEqual([item['sha256'] for item in receipt['foreign_objects']],
                         [hashlib.sha256(p.read_bytes()).hexdigest() for p in (obj, other)])

    def test_object_mutation_during_link_aborts_publication(self):
        source = DECL + 'fn main()->i32 {unsafe {return foreign_value(1)}}'
        obj = self.object('int32_t foreign_value(int32_t x) {return x+11;}')
        self.native(source, [obj])
        before = self.snapshot()
        real_run = subprocess.run
        def mutate_original(command, **kwargs):
            if '-shared' in command:
                obj.write_bytes(obj.read_bytes() + b'changed during link')
            return real_run(command, **kwargs)
        with patch('crank_lang.backends.c.compiler_process.run', side_effect=mutate_original):
            with self.assertRaisesRegex(ValueError, '[Cc]hanged'):
                self.native(source, [obj])
        self.assertEqual(self.snapshot(), before)
        self.execute(12)

    def test_foreign_publication_checks_exact_bytes_for_crlf_sources(self):
        source = DECL + 'fn main()->i32 {unsafe {return foreign_value(1)}}'
        obj = self.object('int32_t foreign_value(int32_t x) {return x+11;}')
        path = self.root / 'main.crk'
        path.write_bytes(source.replace('\n', '\r\n').encode())
        _, checker, diagnostics, sources = compile_path(path)
        self.assertEqual(diagnostics, [])
        self.assertEqual(sources[str(path.resolve())], source)
        ir = lower(checker)
        build(ir, self.output, target='native', foreign_objects=[obj], source_inputs=sources)
        self.execute(12)
        before = self.snapshot()
        path.write_bytes(source.encode())
        with self.assertRaisesRegex(ValueError, 'Source changed'):
            build(ir, self.output, target='native', foreign_objects=[obj])
        self.assertEqual(self.snapshot(), before)

    def test_source_mutation_after_check_or_during_link_aborts_publication(self):
        source = DECL + 'fn main()->i32 {unsafe {return foreign_value(1)}}'
        obj = self.object('int32_t foreign_value(int32_t x) {return x+11;}')
        self.native(source, [obj])
        before = self.snapshot()
        ir = self.compile(source)
        path = self.root / 'main.crk'
        path.write_text(source + '\n// changed after checking\n')
        with self.assertRaisesRegex(ValueError, 'Source changed'):
            build(ir, self.output, target='native', foreign_objects=[obj])
        self.assertEqual(self.snapshot(), before)
        ir = self.compile(source)
        real_run = subprocess.run
        def mutate_source(command, **kwargs):
            if '-shared' in command:
                path.write_text(source + '\n// changed during linking\n')
            return real_run(command, **kwargs)
        with patch('crank_lang.backends.c.compiler_process.run', side_effect=mutate_source):
            with self.assertRaisesRegex(ValueError, 'Source changed'):
                build(ir, self.output, target='native', foreign_objects=[obj])
        self.assertEqual(self.snapshot(), before)
        self.execute(12)

    def test_workspace_output_publication_works_across_temp_filesystems(self):
        # /tmp and the workspace may be separate mounts. Foreign staging must
        # still publish both cache entries and artifacts successfully.
        # Keep the workspace mount, but keep generated files out of the
        # source snapshot taken by other CI shards sharing this checkout.
        outputs = ROOT / 'outputs'
        outputs.mkdir(exist_ok=True)
        temporary = tempfile.TemporaryDirectory(dir=outputs, prefix='.native-c-test-')
        self.addCleanup(temporary.cleanup)
        self.output = Path(temporary.name) / 'nested' / 'out'
        obj = self.object('int32_t foreign_value(int32_t x) {return x+11;}')
        source = DECL + 'fn main()->i32 {unsafe {return foreign_value(1)}}'
        self.native(source, [obj])
        self.execute(12)
        self.assertTrue((self.output / '.native-cache' / 'build.json').is_file())
        self.assertTrue((self.output / 'module.native.json').is_file())
        self.native(source, [obj])
        self.assertFalse([c for c in self.commands if '-c' in c and '-###' not in c])
        self.execute(12)

    def test_object_byte_change_relinks_without_recompiling_guest_units(self):
        source = DECL + 'fn main()->i32 {unsafe {return foreign_value(1)}}'
        obj = self.object('int32_t foreign_value(int32_t x) {return x+11;}')
        self.native(source, [obj])
        self.execute(12)
        previous = obj.stat()
        first_hash = hashlib.sha256(obj.read_bytes()).hexdigest()
        self.object('int32_t foreign_value(int32_t x) {return x+22;}')
        self.assertEqual(obj.stat().st_size, previous.st_size)
        os.utime(obj, ns=(previous.st_atime_ns, previous.st_mtime_ns))
        self.assertNotEqual(hashlib.sha256(obj.read_bytes()).hexdigest(), first_hash)
        self.native(source, [obj])
        self.assertFalse([c for c in self.commands if '-c' in c and '-###' not in c])
        self.execute(23)

    @unittest.skipUnless(shutil.which('lld-link' if WINDOWS else 'ld.lld'), 'LLD required for native LTO')
    def test_uninstrumented_c_objects_link_with_thin_and_full_lto(self):
        obj = self.object('int32_t foreign_value(int32_t x) {return x+11;}')
        source = DECL + 'fn main()->i32 {unsafe {return foreign_value(1)}}'
        for mode in ('thin', 'full'):
            with self.subTest(mode=mode):
                self.native(source, [obj], native_lto=mode, optimize=True)
                self.execute(12)
                self.native(source, [obj], native_lto=mode, optimize=True)
                self.assertFalse([c for c in self.commands if '-c' in c and '-###' not in c])

    def test_failed_foreign_link_preserves_every_previous_artifact_and_cache(self):
        source = DECL + 'fn main()->i32 {unsafe {return foreign_value(1)}}'
        obj = self.object('int32_t foreign_value(int32_t x) {return x+11;}')
        self.native(source, [obj])
        before = self.snapshot()
        self.object('int32_t wrong_name(int32_t x) {return x+11;}')
        with self.assertRaises(subprocess.CalledProcessError):
            self.native(source, [obj])
        self.assertEqual(self.snapshot(), before)
        self.execute(12)

    def test_sanitized_guest_accepts_uninstrumented_foreign_object(self):
        obj = self.object('int32_t foreign_value(int32_t x) {return x+1;}')
        self.native(DECL + '''fn work()->Error!i32 {
            mut heap = system_allocator()
            let b=try buffer(u8,mut heap,3) defer assert_equal(b.len,3)
            unsafe {return foreign_value(b.len as i32)}
        }
        fn main()->i32 {let result=work() catch -1
            assert_equal(result,4) assert_equal(live_allocations(),0) return 0}''', [obj])
        sanitized = self.root / ('sanitized.exe' if WINDOWS else 'sanitized')
        subprocess.run([CLANG, '-std=c11', '-g', '-O1',
            '-fsanitize=address,undefined', '-fsanitize-address-use-after-scope',
            '-fno-omit-frame-pointer', self.output / 'module.c', obj,
            *host_target().link_options(), *host_target().math_library(), '-o', sanitized],
            check=True, capture_output=True, timeout=60)
        result = subprocess.run([sanitized], capture_output=True, text=True, timeout=15,
                                env=sanitizer_environment(CLANG, windows=WINDOWS))
        self.assertEqual((result.returncode, result.stderr), (0, ''))

    def test_permanent_gate_builds_fixture_and_requires_leak_detection(self):
        from tools.checks import conformance
        real_command = conformance.command
        executions = []
        def capture_execution(args, **kwargs):
            if len(args) == 1 and Path(args[0]).name == 'sanitized':
                # The full gate performs this strict execution outside ptrace.
                # Here verify its recipe and evidence without running LSan.
                executions.append(kwargs['env'])
                return subprocess.CompletedProcess(args, 0, b'', b'')
            return real_command(args, **kwargs)
        with patch('tools.checks.conformance.command', side_effect=capture_execution):
            results = conformance.verify_native_c_import_sanitizers(self.output)
        self.assertTrue(all(result['passed'] for result in results), results)
        self.assertEqual(len(executions), 1)
        self.assertIn('detect_leaks=1', executions[0]['ASAN_OPTIONS'])
        self.assertIn('detect_stack_use_after_return=1', executions[0]['ASAN_OPTIONS'])
        self.assertEqual(executions[0]['UBSAN_OPTIONS'], 'halt_on_error=1')
        evidence = json.loads((self.output / 'sanitizer.evidence.json').read_text())
        self.assertFalse(evidence['foreign_object']['instrumented'])
        object_command = next(c for c in evidence['commands'] if '-c' in c)
        self.assertIn('-include', object_command)
        self.assertFalse(any(arg.startswith('-fsanitize') for arg in object_command))
        driver_command = next(c for c in evidence['commands'] if '-fsanitize=address,undefined' in c)
        self.assertIn(str(self.output / 'cleanup.foreign.o'), driver_command)


if __name__ == '__main__':
    unittest.main()
