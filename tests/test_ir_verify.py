"""Malformed emission IR fails early; supported value/place forms remain valid."""
import copy
import unittest
from crank_lang.frontend.frontend import Node, Ty, compile_source
from crank_lang.ir.ir import lower
from crank_lang.ir.ir_verify import IRInvariantError, verify_ir, addressable


class IRVerifyTests(unittest.TestCase):
    def compile(self, source):
        _, _, checker, diagnostics = compile_source(source)
        self.assertEqual(diagnostics, [], [d.message for d in diagnostics])
        return lower(checker)

    def malformed(self, ir):
        with self.assertRaises(IRInvariantError) as caught: verify_ir(ir)
        error = caught.exception.diagnostic
        self.assertEqual(error.code, 'I001')
        self.assertGreater(error.token.line, 0)
        self.assertIn('Compiler IR invariant', error.message)

    def test_missing_and_nonconcrete_runtime_types(self):
        for ty in (None, Ty('T'), Ty('array', Ty('u8'), 'N'), Ty('Box', args=(Ty('i32'),))):
            with self.subTest(ty=ty):
                ir = self.compile('fn main()->i32 {return 1}')
                ir.functions['main'].attrs['return'] = ty
                self.malformed(ir)
        ir = self.compile('fn main()->i32 {return 1}')
        del ir.functions['main'].children[0].children[0].attrs['resolved']
        self.malformed(ir)

    def test_failure_precedence_within_one_function(self):
        # Native-authority checks report before signature, declaration and node
        # checks, even when their offending node follows the other failures.
        source = 'fn main()->i32 {\n let a: i32 = 1\n let b: i32 = a\n return b\n}'
        cases = (
            ({'visit', 'native'}, 'native authority must be directly constructed', 3),
            ({'declaration', 'native'}, 'native authority must be directly constructed', 3),
            ({'visit', 'declaration'}, 'declaration disagrees with binding metadata', 3),
            ({'visit'}, 'value has no resolved type', 2),
        )
        for mutations, message, line in cases:
            with self.subTest(mutations=sorted(mutations)):
                ir = self.compile(source)
                body = ir.functions['main'].children
                if 'visit' in mutations: del body[0].children[0].attrs['resolved']
                if 'declaration' in mutations: body[1].attrs['resolved'] = Ty('u64')
                if 'native' in mutations: body[1].attrs['resolved'] = Ty('NativeAllocator')
                with self.assertRaises(IRInvariantError) as caught: verify_ir(ir)
                self.assertIn(message, caught.exception.diagnostic.message)
                self.assertEqual(caught.exception.diagnostic.token.line, line)

    def test_dangling_cross_function_and_mismatched_binding_references(self):
        for mutation in ('dangling', 'foreign', 'type'):
            ir = self.compile('fn a(x:i32)->i32{return x} fn b(y:i32)->i32{return y}')
            ref = ir.functions['a'].children[0].children[0]
            if mutation == 'dangling': ref.attrs['binding'] = 9999
            elif mutation == 'foreign': ref.attrs['binding'] = ir.functions['b'].attrs['params'][0].attrs['binding']
            else: ref.attrs['resolved'] = Ty('u64')
            self.malformed(ir)

    def test_borrowed_parameters_never_acquire_owning_cleanup(self):
        for mode in ('ref', 'mut'):
            ir = self.compile('fn use(p:'+mode+' Buffer(u8))->usize{return p.len}')
            fn = ir.functions['use']; p = fn.attrs['params'][0]
            fn.children.insert(0, Node('drop', p.token, p.value, attrs={'binding':p.attrs['binding'],'type':p.attrs['type']}))
            self.malformed(ir)

    def test_owning_iterator_alias_never_acquires_cleanup(self):
        ir = self.compile('fn use(p:mut Buffer(Buffer(u8))){for mut child in p {assert_equal(child.len,0)}}')
        loop = ir.functions['use'].children[0]
        identity = loop.attrs['binding']
        loop.attrs['body'].append(Node('drop',loop.token,loop.value,attrs={'binding':identity,'type':ir.binding_info[identity]['type']}))
        self.malformed(ir)

    def test_computed_mutable_and_owner_ref_operands_are_rejected(self):
        ir = self.compile('fn change(n:mut i32){} fn main(){mut n=1 change(mut n)}')
        call = ir.functions['main'].children[1].children[0]
        call.children[1].children[0] = Node('literal', call.token, 1, attrs={'resolved':Ty('i32')})
        self.malformed(ir)
        ir = self.compile('import "base:mem"\n\nerror Error { include mem.Error }\n\nfn read(p:ref Buffer(u8))->usize{return p.len} fn run()->Error!usize { mut heap = system_allocator() let p=try buffer_fill(mut heap,1,1 as u8) return read(p)}')
        call = ir.functions['run'].children[-1].children[0]
        call.children[1] = Node('array', call.token, children=[], attrs={'resolved':Ty('buffer',Ty('u8'))})
        self.malformed(ir)

    def test_arity_and_mutable_call_recipe_match_resolved_signature(self):
        ir = self.compile('fn read(n:ref i32)->i32{return n} fn main()->i32{return read(1)}')
        ir.functions['main'].children[0].children[0].children.pop()
        self.malformed(ir)

    def test_synthetic_length_is_snapshot_real_record_field_is_place(self):
        ir = self.compile('''import "base:mem"

error Error { include mem.Error }

type Count{len:usize}
            fn read(n:ref usize)->usize{return n}
            fn generic(comptime T:Type,n:ref T)->T{return n}
            fn run()->Error!usize {
                mut heap = system_allocator()
                let a=[2]u8{1,2} let view=view(a) let p=try buffer_fill(mut heap,1,1 as u8)
                let c=Count{len:7}
                return read(a.len)+read(view.len)+read(p.len)+read(c.len)+generic(usize,3)
            }''')
        verify_ir(ir)
        ret = ir.functions['run'].children[-1]
        from crank_lang.frontend.frontend import expression_children
        members=[]
        def visit(n):
            if n.kind=='member': members.append(n)
            for c in expression_children(n): visit(c)
        visit(ret)
        self.assertEqual([addressable(m) for m in members], [False,False,False,True])

    def test_rooted_readonly_alias_void_results_and_type_operands_survive(self):
        self.compile('''import "base:mem"

error Error { include mem.ArenaError, include mem.Error, Expected = "expected" }

fn read(p:ref Buffer(u8))->usize{return p.len}
            fn run()->Error!usize {
                mut heap = system_allocator()
                mut a=try arena(mut heap, 64) let p=try buffer_reserve(u8,mut a,1)
                return read(p)
            }
            fn empty()->Error!void {fail Error.Expected}
            fn main(){empty() catch assert(true)}
        ''')


    def test_borrow_storage_type_mismatch_is_rejected(self):
        ir = self.compile('fn read(n:ref i32)->i32{return n} fn main()->i32{let n=1 return read(n)}')
        ir.functions['read'].attrs['params'][0].attrs['type'] = Ty('i64')
        identity = ir.functions['read'].attrs['params'][0].attrs['binding']
        ir.binding_info[identity]['type'] = Ty('i64')
        ir.functions['read'].children[0].children[0].attrs['resolved'] = Ty('i64')
        self.malformed(ir)

    def test_context_fields_mutable_aliases_and_lowered_enum_bindings(self):
        self.compile('''context Counter{value:mut i32}
            enum E{Value(i32),Empty}
            fn bump(n:mut i32){n+=1}
            fn use() using Counter {bump(mut context.value)}
            fn inspect(e:E)->i32 {match e {E.Value(n){return n} E.Empty{return 0}}}
            fn main(){mut n=1 if true {let alias=mut n bump(mut alias)}
                with Counter=Counter{value:0}{use()}
            }
        ''')

    def test_supplied_ir_is_verified_by_both_emitters(self):
        from crank_lang.backends.c.backend import CBackend
        from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
        ir = self.compile('fn main()->i32{return 1}')
        ir.functions['main'].attrs['return'] = Ty('T')
        for emitter in (CBackend, DirectWasmBackend):
            with self.subTest(emitter=emitter.__name__):
                with self.assertRaises(IRInvariantError): emitter(copy.deepcopy(ir))

    def test_implicit_context_precedes_same_named_scalar_binding(self):
        ir = self.compile('''context C{value:mut i32}
            context D{value:mut i32}
            fn unused(context:i32){}
            fn use(context:i32)->i32 using C {
                with D=D{value:3}{context.value+=1}
                return context.value
            }
        ''')
        fn = ir.functions['use']
        reference = fn.children[-1].children[0].children[0]
        self.assertEqual(reference.value,'context')
        self.assertNotIn('binding',reference.attrs)
        reference.attrs['binding'] = fn.attrs['params'][0].attrs['binding']
        self.malformed(ir)
        _,_,_,diagnostics = compile_source('fn bad(context:i32)->i32{return context}')
        self.assertEqual(diagnostics[0].code,'E140')

    def test_implicit_context_type_must_match_nearest_capability(self):
        ir = self.compile('context C{n:mut i32} context D{n:mut i32} fn use()->i32 using C{return context.n}')
        ir.functions['use'].children[0].children[0].children[0].attrs['resolved']=Ty('D')
        self.malformed(ir)
