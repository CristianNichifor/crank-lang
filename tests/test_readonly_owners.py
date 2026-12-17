"""Readonly parameters share stable owners and snapshot copyable expressions."""
import unittest
import test_arena_domains as helpers

class ReadonlyOwnerTests(unittest.TestCase):
    compile=helpers.ArenaDomainTests.compile
    compare=helpers.ArenaDomainTests.compare
    reject=helpers.ArenaDomainTests.reject
    execute=helpers.ArenaDomainTests.execute

    def test_owner_is_shared_without_consumption_or_callee_drop(self):
        self.compare('''
            import "base:mem"
            error Error { include mem.Error }
            fn first(bytes:ref Buffer(u8))->u8 {return bytes[0]}
            fn length(comptime T:Type,bytes:ref Buffer(T))->usize {return bytes.len}
            fn work()->Error!i32 {
                mut heap = system_allocator()
                let bytes=try buffer.fill(mut heap,2,7 as u8)
                assert_equal(first(bytes),7 as u8)
                assert_equal(bytes[0],7 as u8)
                assert_equal(length(u8,bytes),2)
                assert_equal(first(bytes),7 as u8)
                return 31
            }
            export extern "C" fn probe()->i32 {let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',31)

    def test_owned_buffer_policy_borrows_both_operands(self):
        self.compare('''
            import "base:mem"
            error Error { include mem.Error }
            fn hash(bytes:ref Buffer(u8))->u64 {
                mut h:u64=7
                for byte in view(bytes) {h=(h*31+byte as u64)%1000000007}
                return h
            }
            fn equal(a:ref Buffer(u8),b:ref Buffer(u8))->bool {return view(a)==view(b)}
            keypolicy Bytes(Buffer(u8)){hash:hash,equal:equal}
            fn work()->Error!i32 {
                mut heap = system_allocator()
                let a=try buffer.fill(mut heap,2,9 as u8) let b=try buffer.fill(mut heap,2,9 as u8)
                assert(key_equal(Bytes,a,b))
                assert(key_equal(Bytes,a,a))
                assert_equal(key_hash(Bytes,a),key_hash(Bytes,b))
                assert_equal(a[0],9 as u8) assert_equal(b[0],9 as u8)
                return 37
            }
            export extern "C" fn probe()->i32 {let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',37)

    def test_ref_rejects_mutation_transfer_returned_alias_and_pending_write(self):
        sources=[
            'fn bad(p:ref Buffer(u8)){p[0]=1 as u8}',
            'fn consume(p:Buffer(u8)){} fn bad(p:ref Buffer(u8)){consume(move p)}',
            'fn bad(p:ref Buffer(u8))->Buffer(u8){return move p}',
            'fn bad(p:Buffer(u8))->[]u8{return view(p)}',
            'import "base:mem"\nerror Error { include mem.Error }\nfn bad(comptime T:Type,p:ref T)->T{return move p} '
            'fn main()->Error!void { mut heap = system_allocator() let p=try buffer.fill(mut heap,1,1 as u8) let q=bad(Buffer(u8),p) return}',
            'import "base:mem"\nerror Error { include mem.Error }\nfn use(p:ref Buffer(u8),n:usize)->u8{return p[0]} '
            'fn change(p:mut Buffer(u8))->usize {buffer.grow(mut p,2) catch assert(true) return p.len} '
            'fn main()->Error!void { mut heap = system_allocator() mut p=try buffer.fill(mut heap,1,1 as u8) print(use(p,change(mut p))) return}',
        ]
        for source in sources:
            with self.subTest(source=source[:60]):self.reject(source,('E110','E122','E160','E171','E172','E112'))

    def test_rooted_readonly_parameters_retain_roots_without_owning_cleanup(self):
        source='''import "base:mem"
error Error { include mem.ArenaError, include mem.Error }
fn length(p:ref Buffer(u8))->usize {return p.len}
            fn forward(p:ref Buffer(u8))->usize {return length(p)}
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut a=try arena(mut heap, 128) let b=try buffer.reserve(u8,mut a,1)
                assert_equal(forward(b),0)
                assert_equal(live_allocations(),2)
                assert_equal(forward(b),0)
                assert_equal(arena_remaining(mut a),96)
                return 43
            }
            export extern "C" fn probe()->i32 {let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        '''
        self.compare(source,43)
        ir=self.compile(source)
        for name in ('length','forward'):
            parameter=ir.functions[name].attrs['params'][0]
            self.assertTrue(parameter.attrs['readonly'])
            self.assertFalse(any(n.kind=='drop' and n.attrs.get('binding')==parameter.attrs['binding']
                                 for n in ir.functions[name].children))

    def test_copyable_readonly_temporaries_and_scalar_places(self):
        self.compare('''type Pair{a:i32,b:i32}
            fn sum(p:ref Pair)->i32 {return p.a+p.b}
            fn number(p:ref u64)->u64 {return p}
            fn bump(n:mut i32)->i32 {n+=1 return n}
            fn integer(p:ref i32)->i32 {return p}
            export extern "C" fn probe()->i32 {
                assert_equal(sum(Pair{a:1,b:2}),3)
                assert_equal(number(42),42 as u64)
                mut n:u64=17 assert_equal(number(n),17 as u64)
                mut count:i32=0 assert_equal(integer(bump(mut count)),1) assert_equal(count,1)
                return 47
            }''',47)

    def test_public_ref_abi_and_owned_temporaries_are_rejected(self):
        self.reject('export extern "C" fn look(p:ref i32)->i32{return p}',('E325',))
        self.reject('''import "base:mem"
error Error { include mem.Error }
fn read(p:ref Buffer(u8))->usize{return p.len}
            fn main()->Error!void { mut heap = system_allocator() print(read(try buffer.fill(mut heap,1,1 as u8))) return}''',('E122','E160'))
        self.reject('fn write(p:ref i32){p=2}',('E110',))

    def test_owning_policy_requires_consistent_readonly_operands(self):
        for source in [
            '''fn h(p:Buffer(u8))->u64{return 0}
            fn e(a:Buffer(u8),b:Buffer(u8))->bool{return true}
            keypolicy Bad(Buffer(u8)){hash:h,equal:e}''',
            '''fn h(p:ref Buffer(u8))->u64{return 0}
            fn e(a:Buffer(u8),b:Buffer(u8))->bool{return true}
            keypolicy Bad(Buffer(u8)){hash:h,equal:e}''',
            '''fn h(p:ref i32)->u64{return 0}
            fn e(a:i32,b:i32)->bool{return a==b}
            keypolicy Bad(i32){hash:h,equal:e}''',
        ]:
            with self.subTest(source=source[:60]):self.reject(source,('E184',))

    def test_ref_fixed_raw_array_snapshots_and_views_after_loan_end(self):
        raw='[64]u8{'+','.join(['85']*64)+'}'
        self.compare('''
            import "base:mem"
            error Error { include mem.ArenaError, include mem.Error }
            fn inspect(raw:ref [64]u8)->i32 {
                let copy=raw let view=view(raw)
                return copy[0] as i32+view[63] as i32
            }
            fn work()->Error!i32 {
                mut raw=BACKING mut a=try arena_from_slice(mut raw)
                let b=try buffer.reserve(u8,mut a,1) assert_equal(b.len,0)
                assert_equal(arena_remaining(mut a),32)
                return inspect(raw)
            }
            export extern "C" fn probe()->i32 {let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        '''.replace('BACKING',raw),85)

    def test_synthetic_lengths_and_capacities_are_value_snapshots(self):
        self.compare('''
            import "base:mem"
            error Error { include mem.Error }
            fn read(n:ref usize)->usize {return n}
            fn work()->Error!i32 {
                mut heap = system_allocator()
                let bytes=try buffer.reserve(u8,mut heap,5)
                let filled=try buffer.fill(mut heap,3,7 as u8)
                let raw=[2]u8{1,2} let view=view(raw)
                let text="abcd"
                assert_equal(read(bytes.len),0)
                assert_equal(read(filled.len),3)
                assert_equal(read(raw.len),2)
                assert_equal(read(view.len),2)
                assert_equal(read(text.len),4)
                assert_equal(read(buffer.capacity(bytes)),5)
                return 53
            }
            export extern "C" fn probe()->i32 {let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',53)
