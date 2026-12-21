"""Native C interop for borrowed u8 slices only."""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from crank_lang.backends.c.native_build import COFF, host_target
from crank_lang.backends.c.backend import CBackend, build
from crank_lang.frontend.frontend import Fault
from crank_lang.ir.ir import lower
from crank_lang.frontend.modules import compile_path


ROOT = Path(__file__).resolve().parents[1]
CLANG = shutil.which('clang')


class CBufferInteropTests(unittest.TestCase):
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

    def reject(self, source, code='E210'):
        with self.assertRaises(Fault, msg=source) as caught:
            self.compile(source)
        self.assertEqual(caught.exception.diagnostic.code, code)
        return caught.exception.diagnostic

    @unittest.skipUnless(CLANG, 'Clang required for native C interop')
    def test_checksum_write_order_zero_length_and_owner_cleanup(self):
        fixture = self.root / 'bytes.c'
        fixture.write_text('''
            #include <stddef.h>
            #include <stdint.h>
            static uint32_t events, marker_calls, checksum_calls;
            uint32_t mark(void) { ++marker_calls; events = events * 10 + 1; return 5; }
            uint32_t byte_sum(const uint8_t *bytes, size_t length, uint32_t seed) {
                ++checksum_calls; events = events * 10 + 2;
                uint32_t result = seed;
                for (size_t i = 0; i < length; ++i) result += bytes[i];
                return result;
            }
            void byte_set_first(uint8_t *bytes, size_t length, uint32_t value) {
                if (length != 0) bytes[0] = (uint8_t)value;
            }
            uint32_t observed_events(void) { return events; }
            uint32_t observed_calls(void) { return marker_calls * 100 + checksum_calls; }
        ''')
        source = '''import "base:mem"

error Error { include mem.Error }

            extern "C" fn byte_sum(bytes:[]u8, seed:u32)->u32;
            extern "C" fn byte_set_first(bytes:mut []u8, value:u32)->void;
            extern "C" fn mark()->u32;
            extern "C" fn observed_events()->u32;
            extern "C" fn observed_calls()->u32;
            fn use_owner()->Error!void {
                mut heap = system_allocator()
                let bytes=try buffer.fill(mut heap,3,2 as u8)
                unsafe { assert_equal(byte_sum(bytes,1),7) }
                return
            }
            fn main()->Error!i32 {
                mut heap = system_allocator()
                mut bytes=[3]u8 {1,2,3}
                unsafe {
                    print(byte_sum(bytes,mark()))
                    print(observed_events())
                    byte_set_first(mut bytes,9 as u32)
                    print(byte_sum(bytes,0))
                    print(observed_calls())
                    let empty=try buffer(u8,mut heap,0)
                    print(byte_sum(empty,7))
                }
                try use_owner()
                assert_equal(live_allocations(),0)
                return 0
            }
        '''
        ir = self.compile(source)
        backend = CBackend(ir)
        imports = backend.foreign_header()
        self.assertIn('uint32_t byte_sum(const uint8_t *, size_t, uint32_t);', imports)
        self.assertIn('void byte_set_first(uint8_t *, size_t, uint32_t);', imports)
        program = self.output / host_target().program_name
        if host_target() == COFF:
            # --foreign-object currently validates ELF inputs only.
            build(ir, self.output, target='native', emit='c')
            subprocess.run([CLANG, '-std=c11', self.output / 'module.c', fixture, *COFF.link_options(),
                            '-o', program], check=True, capture_output=True, timeout=30)
        else:
            obj = self.root / 'bytes.o'
            subprocess.run([CLANG, '-std=c11', '-fPIC', '-c', fixture, '-o', obj],
                           check=True, capture_output=True, timeout=30)
            build(ir, self.output, target='native', foreign_objects=(obj,))
        result = subprocess.run([program], capture_output=True,
                                text=True, timeout=15)
        self.assertEqual((result.returncode, result.stdout), (0, '11\n12\n14\n102\n7\n'),
                         result.stderr)

    def test_only_slices_of_c_values_are_admitted(self):
        for ty in ('[]bool', '[]str', '[][]u8', 'Buffer(u8)', 'ref i32', 'str'):
            with self.subTest(ty=ty):
                self.reject(f'extern "C" fn bad(bytes:{ty})->void; fn main() {{}}')
        self.reject('extern "C" fn bad()->[]u8; fn main() {}')
        self.reject('extern "C" fn bad(bytes:mut i32)->void; fn main() {}')
        self.reject('extern "C" fn bad(comptime bytes:[]u8)->void; fn main() {}')

    def test_foreign_slice_calls_keep_unsafe_and_mutability_rules(self):
        declaration = 'extern "C" fn inspect(bytes:[]u8)->u64;\n'
        self.reject(declaration + 'fn main()->u64 {return inspect([1]u8{1})}', 'E211')
        with self.assertRaises(Fault) as caught:
            self.compile(declaration + '''fn main()->usize {unsafe {
                mut bytes=[1]u8 {1}
                return inspect(mut bytes)
            }}''')
        self.assertEqual(caught.exception.diagnostic.code, 'E111')
        mutable = 'extern "C" fn write(bytes:mut []u8)->void;\n'
        with self.assertRaises(Fault):
            self.compile(mutable + '''fn main() {let bytes=[1]u8{1}
                unsafe {write(mut bytes)}
            }''')
        self.reject('extern "C" fn bad(bytes:ref []u8)->void; fn main() {}')

    def test_byte_slice_declarations_remain_native_only(self):
        from crank_lang.frontend.frontend import reject_foreign_features
        ir = self.compile('extern "C" fn inspect(bytes:[]u8)->void; fn main() {}')
        with self.assertRaisesRegex(Fault, 'native target'):
            reject_foreign_features(ir, 'wasm')

    def test_signature_conflict_includes_slice_write_qualifier(self):
        (self.root / 'readonly.crk').write_text(
            'extern "C" fn exchange(bytes:[]u8)->void; export fn read()->i32 {unsafe {exchange([1]u8{0}) return 0}}')
        (self.root / 'mutable.crk').write_text(
            'extern "C" fn exchange(bytes:mut []u8)->void; export fn write()->i32 {mut b=[1]u8{0} unsafe {exchange(mut b) return 0}}')
        entry = self.root / 'main.crk'
        entry.write_text('import readonly.{read}\nimport mutable.{write}\nfn main()->i32 {return read()+write()}')
        _, _, diagnostics, _ = compile_path(entry)
        self.assertTrue(diagnostics)
        self.assertEqual(diagnostics[0].code, 'E210')

    def test_forged_foreign_declaration_still_fails_ir_verification(self):
        from crank_lang.frontend.frontend import Ty
        ir = self.compile('extern "C" fn inspect(bytes:[]u8)->void; fn main() {}')
        function = next(iter(ir.foreign_functions.values()))
        function.attrs['params'][0].attrs['type'] = Ty('slice', Ty('bool'))
        from crank_lang.ir.ir_verify import IRInvariantError, verify_ir
        with self.assertRaises(IRInvariantError):
            verify_ir(ir)


if __name__ == '__main__':
    unittest.main()
