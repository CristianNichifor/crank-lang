"""Static native authority and descriptor boundary checks; no native execution."""
import copy
from pathlib import Path
import tempfile
import unittest

from tools.checks.conformance import checked
from crank_lang.frontend.frontend import Fault, Node, Ty, compile_source, expression_children, reject_foreign_features
from crank_lang.ir.ir import lower
from crank_lang.ir.ir_verify import verify_ir

DECL = 'import "base:mem"\nerror Error { include mem.Error, include mem.PopError }\nextern "C" allocator pool;\n'
OPEN = 'mut a=try native_allocator(pool) '


class NativeProviderFrontendTests(unittest.TestCase):
    def compile(self, source, modules=None):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'probe.crk'
            path.write_text(source)
            for name, text in (modules or {}).items(): (Path(directory) / name).write_text(text)
            return checked(path)

    def reject(self, source, modules=None):
        with self.assertRaises(Fault): self.compile(source, modules)

    def walk(self, node):
        yield node
        for child in expression_children(node): yield from self.walk(child)
        for key in ('body', 'else'):
            for child in node.attrs.get(key, ()): yield from self.walk(child)

    def test_descriptor_constructor_and_root_are_preserved(self):
        ir = self.compile(DECL+'fn probe()->Error!usize { unsafe { '+OPEN+
                          'let b=try buffer.reserve(u8,mut a,8) return buffer.capacity(b) } }')
        self.assertEqual(ir.native_providers['pool'].kind, 'foreign_allocator')
        constructor = next(n for n in self.walk(ir.functions['probe']) if n.kind == 'call' and n.children[0].value == 'native_allocator')
        self.assertEqual(constructor.attrs['native_provider_symbol'], 'pool')
        self.assertEqual(list(expression_children(constructor)), [])
        bindings = {v['name']: (k, v) for k, v in ir.binding_info.items()}
        self.assertEqual(bindings['b'][1]['arena_roots'], [bindings['a'][0]])
        self.assertEqual(bindings['a'][1]['arena_kind'], 'native')
        self.assertIn('native_providers', ir.dump())

    def test_erased_recursive_helper_and_collection_roots(self):
        ir = self.compile('''import "core:owned_list"
            import "base:mem"
            error Error { include mem.Error }
            extern "C" allocator pool;
            fn allocate(a:mut Allocator,n:usize)->Error!Buffer(u8) {
                if n>0 { return allocate(mut a,n-1) }
                return try buffer.reserve(u8,mut a,2)
            }
            fn probe()->Error!usize { unsafe {
                mut a=try native_allocator(pool)
                let bytes=try allocate(mut a,2)
                mut rows=try owned_list.new(Buffer(u8),mut a)
                try owned_list.push(Buffer(u8),mut rows,move bytes)
                return 0
            } }''')
        bindings = {v['name']: (k, v) for k, v in ir.binding_info.items() if v['kind']=='local'}
        self.assertIn(bindings['a'][0], bindings['bytes'][1]['arena_roots'])
        self.assertIn(bindings['a'][0], bindings['rows'][1]['arena_roots'])

    def test_nested_children_keep_their_own_provider_roots(self):
        ir = self.compile(DECL+'''type Row { bytes:Buffer(u8) }
        fn probe()->Error!usize { unsafe {
            mut a=try native_allocator(pool)
            mut b=try native_allocator(pool)
            mut rows=try buffer.reserve(Row,mut a,1)
            let child=try buffer.reserve(u8,mut b,1)
            try buffer.push(mut rows,Row {bytes:move child})
            let extracted=try buffer.pop(mut rows)
            return extracted.bytes.len
        } }''')
        bindings = {v['name']: (k, v) for k, v in ir.binding_info.items()}
        self.assertIn(bindings['b'][0], bindings['extracted'][1]['arena_roots'])
        self.assertNotIn(bindings['a'][0], bindings['extracted'][1]['arena_roots'])
        self.assertIn(bindings['a'][0], bindings['rows'][1]['arena_roots'])
        self.assertIn(bindings['b'][0], bindings['rows'][1]['arena_roots'])

    def test_actual_cleanup_rejects_early_provider_close(self):
        from crank_lang.semantics.arena_provenance import verify_arena_cleanup
        ir = self.compile(DECL+'fn probe()->Error!usize { unsafe { '+OPEN+
                          'let bytes=try buffer.reserve(u8,mut a,1) return bytes.len } }')
        body = ir.functions['probe'].children[0].attrs['body']
        binding = next(k for k, v in ir.binding_info.items() if v['name']=='a')
        provider_drop = Node('drop',body[0].token,'a',attrs={'binding':binding,'type':Ty('NativeAllocator')})
        owner_position = next(i for i, n in enumerate(body) if n.kind=='bind' and n.value=='bytes')
        body.insert(owner_position+1,provider_drop)
        with self.assertRaises(Fault): verify_arena_cleanup(ir)

    def test_direct_mutable_native_parameter(self):
        self.compile(DECL+'''fn allocate(a:mut NativeAllocator)->Error!Buffer(u8) {
            return try buffer.reserve(u8,mut a,1)
        } fn probe()->Error!void { unsafe { '''+OPEN+'''let b=try allocate(mut a) return } }''')

    def test_authority_escape_forms_are_rejected(self):
        bodies = [
            'let copy=a return', 'let copy=move a return', 'let alias=mut a return',
            'let n=a as u64 return', 'assert_equal(a,a) return', 'arena_reset(mut a) return',
            'defer borrow(mut a) return', 'let b=try buffer.reserve(u8,mut a,1) defer print(b.len) return',
        ]
        for body in bodies:
            with self.subTest(body=body):
                self.reject(DECL+'fn borrow(a:mut NativeAllocator) {} fn probe()->Error!void { unsafe { '+OPEN+body+' } }')

    def test_constructor_must_be_immediate_mutable_try_binding(self):
        for body in ['let a=try native_allocator(pool) return',
                     'mut a=native_allocator(pool) return',
                     'native_allocator(pool) return',
                     'mut a=try (native_allocator(pool) catch native_allocator(pool)) return']:
            with self.subTest(body=body): self.reject(DECL+'fn probe()->Error!void { unsafe { '+body+' } }')
        self.reject(DECL+'fn probe()->Error!void { '+OPEN+'return }')

    def test_no_return_storage_embedding_or_generic_authorities(self):
        sources = ['fn leak()->Error!NativeAllocator { unsafe { return try native_allocator(pool) } }',
                   'type Box { a:NativeAllocator }', 'fn take(a:NativeAllocator) {}',
                   'export extern "C" fn take(a:mut NativeAllocator) {}',
                   'type Box(T) { value:T } fn take(a:Box(NativeAllocator)) {}',
                   'fn generic(comptime T:Type) {} fn probe() { generic(NativeAllocator) }',
                   'fn leak()->Error!Buffer(u8) { unsafe { '+OPEN+'return try buffer.reserve(u8,mut a,1) } }']
        for source in sources:
            with self.subTest(source=source): self.reject(DECL+source)

    def test_hidden_store_cannot_outlive_provider(self):
        self.reject(DECL+'''fn probe()->Error!void { mut heap = system_allocator() unsafe {
            mut dst=try buffer.reserve(Buffer(u8),mut heap,1)
            '''+OPEN+'''let b=try buffer.reserve(u8,mut a,1)
            try buffer.push(mut dst,move b) print(dst.len) return
        } }''')

    def test_descriptors_are_not_runtime_values(self):
        for value in ('pool', 'native_allocator(1)', 'native_allocator(unknown)'):
            with self.subTest(value=value):
                self.reject(DECL+'fn probe()->Error!void { unsafe { let n='+value+' return } }')

    def test_module_visibility_and_exact_symbol_identity(self):
        module = 'export extern "C" allocator foreign_pool;'
        ir = self.compile('import storage.{foreign_pool}\nimport "base:mem"\nerror Error { include mem.Error }\nfn probe()->Error!void { unsafe { mut a=try native_allocator(foreign_pool) return } }', {'storage.crk': module})
        self.assertEqual(next(iter(ir.native_providers.values())).attrs['c_symbol'], 'foreign_pool')
        self.reject('import storage.{foreign_pool}\nfn main() {}', {'storage.crk': module.replace('export ', '')})
        self.reject('import storage.{open}\nimport "base:mem"\nerror Error { include mem.Error }\nfn probe()->Error!void { unsafe { mut a=try native_allocator(foreign_pool) return } }',
                    {'storage.crk': 'extern "C" allocator foreign_pool; export fn open() {}'})

    def test_symbol_collision_and_reserved_symbols(self):
        self.reject('extern "C" allocator pool; extern "C" fn pool();')
        self.reject('import one.{open}\nimport two.{call}\nfn main() {}',
                    {'one.crk': 'extern "C" allocator same; export fn open() {}',
                     'two.crk': 'extern "C" fn same(); export extern "C" fn call() {}'})
        for name in ('main', 'uni_pool', 'UNI_pool', 'u_function_pool', 'int'):
            with self.subTest(name=name): self.reject('extern "C" allocator '+name+';')

    def test_unused_provider_rejected_by_nonnative_engines(self):
        ir = self.compile(DECL+'fn main() {}')
        for target in ('interpreter', 'wasm', 'direct wasm', 'native freestanding'):
            with self.subTest(target=target):
                with self.assertRaises(Fault): reject_foreign_features(ir, target)
        type_only = self.compile('fn borrow(a:mut NativeAllocator) {}')
        with self.assertRaises(Fault): reject_foreign_features(type_only, 'wasm')
        from crank_lang.interpreter.runtime import Interpreter
        with self.assertRaises(Fault): Interpreter(ir)

    def test_unused_generic_native_features_survive_lowering(self):
        from crank_lang.interpreter.runtime import Interpreter
        sources = [
            'fn helper(comptime T:Type,a:mut NativeAllocator) {}',
            'fn helper(comptime T:Type) -> i32 { unsafe { return c_value(1) } }',
        ]
        for source in sources:
            with self.subTest(source=source):
                ir = self.compile('extern "C" fn c_value(x:i32)->i32; '+source+' fn main() {}' if 'c_value' in source else source+' fn main() {}')
                self.assertNotIn('helper', ir.functions)
                self.assertIsNotNone(ir.source_native_only_token)
                for target in ('wasm', 'direct wasm', 'native freestanding'):
                    with self.subTest(target=target):
                        with self.assertRaises(Fault) as caught: reject_foreign_features(ir, target)
                        self.assertEqual(caught.exception.diagnostic.code, 'E212')
                        self.assertEqual(caught.exception.diagnostic.token.text, 'a' if 'NativeAllocator' in source else 'extern')
                with self.assertRaises(Fault): Interpreter(ir)
        ordinary = self.compile('fn helper(comptime T:Type) {} fn main() {}')
        self.assertIsNone(ordinary.source_native_only_token)
        reject_foreign_features(ordinary, 'wasm')

    def test_forged_ir_descriptor_and_constructor_rejected(self):
        original = self.compile(DECL+'fn main()->Error!void { unsafe { '+OPEN+'return } }')
        for mutation in ('symbol', 'missing', 'unsafe', 'mutable'):
            ir = copy.deepcopy(original)
            function = ir.functions['main']
            constructor = next(n for n in self.walk(function) if n.kind=='call' and n.children[0].value=='native_allocator')
            if mutation == 'symbol': constructor.attrs['native_provider_symbol']='other'
            elif mutation == 'missing': ir.native_providers={}
            elif mutation == 'unsafe': function.children=function.children[0].attrs['body']
            elif mutation == 'mutable':
                next(n for n in self.walk(function) if n.kind=='bind').attrs['mutable']=False
            with self.subTest(mutation=mutation):
                with self.assertRaises(Fault): verify_ir(ir)

    def test_provider_free_dump_schema_is_unchanged(self):
        self.assertNotIn('native_providers', self.compile('fn main() {}').dump())
