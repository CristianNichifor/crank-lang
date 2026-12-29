"""Independent contracts for nonowning ref and !ref result values."""
import unittest
import test_arena_domains as helpers

PRELUDE = '''
import "base:mem"
error Error { include mem.ArenaError, include mem.PopError, Missing = "key not found", Expected = "expected" }
fn reserve(comptime T:Type,capacity:usize)->Error!Buffer(T){ mut heap = system_allocator() return try buffer.reserve(T,mut heap,capacity)}
fn at(comptime T:Type,items:ref Buffer(T),index:usize)->Error!ref T {
    if index>=items.len {fail Error.Missing}
    return ref items[index]
}
'''


def program(source):
    """The source behind the prelude, whose Error has the errors of each map it uses."""
    maps=''.join(f'include {name}.Error, ' for name in ('core_map','key_map') if f'as {name}' in source or f'core:{name}"' in source)
    return PRELUDE.replace('error Error { ','error Error { '+maps)+source


class BorrowedResultTests(unittest.TestCase):
    compile=helpers.ArenaDomainTests.compile
    execute=helpers.ArenaDomainTests.execute
    def compare(self,source,expected):
        return helpers.ArenaDomainTests.compare(self,program(source),expected)
    def reject(self,source,codes=('E103','E110','E120','E122','E160','E171','E172')):
        from crank_lang.frontend.frontend import Fault
        with self.assertRaises(Fault) as caught:self.compile(program(source))
        self.assertIn(caught.exception.diagnostic.code,codes)
        self.assertFalse(caught.exception.diagnostic.code.startswith('I'))

    def test_present_empty_owner_missing_and_shared_references_do_not_allocate(self):
        self.compare('''
            fn length(data:ref Buffer(u8))->usize{return data.len}
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut items=try reserve(Buffer(u8),1)
                let empty=try buffer.reserve(u8,mut heap,0) try buffer.push(mut items,move empty)
                assert_equal(live_allocations(),1)
                let raw=at(Buffer(u8),items,0)
                let first=try raw let second=try at(Buffer(u8),items,0)
                assert_equal(length(first),0) assert_equal(second.len,0)
                let fallback=at(Buffer(u8),items,1) catch try at(Buffer(u8),items,0)
                assert_equal(live_allocations(),1) assert_equal(fallback.len,0)
                return 43
            }
            export extern "C" fn probe()->i32{let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',43)

    def test_field_and_slice_projection_generic_forwarding_and_scalar_copy(self):
        self.compare('''
            type Packet{bytes:Buffer(u8),number:i32}
            fn relay(comptime T:Type,value:ref T)->ref T{return ref value}
            fn inspect(packet:ref Packet)->usize{return packet.bytes.len}
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut packets=try buffer.reserve(Packet,mut heap,1)
                let bytes=try buffer.fill(mut heap,2,7 as u8)
                try buffer.push(mut packets,Packet{bytes:move bytes,number:9})
                let found=try at(Packet,packets,0)
                let forwarded=relay(Packet,found)
                let view=view(forwarded.bytes)
                assert_equal(inspect(found),2) assert_equal(view[1],7 as u8)
                let copied=found.number
                try buffer.grow(mut packets,2)
                assert_equal(copied,9)
                return 47
            }
            export extern "C" fn probe()->i32{let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',47)

    def test_catch_unions_two_maps_and_forwarded_try_preserves_both_roots(self):
        self.compare('''
            fn choose(comptime T:Type,a:ref Buffer(T),b:ref Buffer(T),missing:bool)->Error!ref T {
                if missing {return at(T,a,9) catch try at(T,b,0)}
                return at(T,a,0)
            }
            fn forward(comptime T:Type,a:ref Buffer(T),b:ref Buffer(T),missing:bool)->Error!ref T {
                return choose(T,a,b,missing)
            }
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut a=try buffer.reserve(i32,mut heap,1) try buffer.push(mut a,7)
                mut b=try buffer.reserve(i32,mut heap,1) try buffer.push(mut b,9)
                let found=try forward(i32,a,b,true)
                assert_equal(live_allocations(),2)
                return number(found)+44
            }
            fn number(value:ref i32)->i32{return value}
            export extern "C" fn probe()->i32{let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',53)

    def test_uninspected_error_wrapper_pins_owner_until_later_use(self):
        prefix='''fn work()->Error!void {
            mut heap = system_allocator()
            mut items=try buffer.reserve(i32,mut heap,1) try buffer.push(mut items,7)
            let pending=at(i32,items,0)
        '''
        for action in ('try buffer.grow(mut items,2)','items[0]=9','consume(move items)'):
            with self.subTest(action=action):
                self.reject('fn consume(items:Buffer(i32)){} '+prefix+action+' let found=try pending return}')

    def test_ref_projection_blocks_owner_mutation_and_copying_owned_fields(self):
        prefix='''type Packet{bytes:Buffer(u8),number:i32}
            fn consume(bytes:Buffer(u8)){}
            fn work()->Error!void {
                mut heap = system_allocator()
                mut items=try buffer.reserve(Packet,mut heap,1)
                let bytes=try buffer.fill(mut heap,1,7 as u8)
                try buffer.push(mut items,Packet{bytes:move bytes,number:9})
                let found=try at(Packet,items,0)
        '''
        for action in ('found.number=1','try buffer.grow(mut found.bytes,2)',
                       'let duplicate=found.bytes','consume(move found.bytes)',
                       'try buffer.grow(mut items,2)'):
            with self.subTest(action=action):
                self.reject(prefix+action+' assert_equal(found.number,9) return}')

    def test_local_temporary_mutable_and_consumed_backing_cannot_escape(self):
        for source in (
            'fn bad()->ref i32 {let value=7 return ref value}',
            'fn bad(value:i32)->ref i32{return ref value}',
            'fn bad(value:mut i32)->ref i32{return ref value}',
            'fn bad()->Error!ref Buffer(u8){ mut heap = system_allocator() let value=try buffer.reserve(u8,mut heap,0) return ref value}',
            'fn lend(value:ref i32)->ref i32{return ref value} fn main(){let value=lend(7)}',
        ):
            with self.subTest(source=source[:60]):self.reject(source)

    def test_reference_values_are_not_storable_or_public_owner_abi(self):
        for source in (
            # Shared record fields may refer to a plain T. A borrowed target is still forbidden.
            'type Stored(comptime T:Type){value:ref T} fn bad(s:ref Stored([]u8)){}',
            'type Stored{value:[2]ref i32}',
            'type Inner{value:ref i32} type Stored{inner:ref Inner}',
            'enum Stored{Value(ref i32)}',
            'context Stored{value:ref i32}',
            'type Box(comptime T:Type){code:i32} fn main(){let tag=Box(ref i32){code:0}}',
            'export extern "C" fn bad(value:ref i32)->ref i32{return ref value}',
        ):
            with self.subTest(source=source[:60]):self.reject(source,('E103','E120','E122','E130','E172','E184','E325'))

    def test_temporary_error_wrapper_forwarding_and_recursive_generic_reborrow(self):
        self.compare('''
            fn pass(comptime T:Type,result:Error!ref T)->Error!ref T{return result}
            fn recursive(comptime T:Type,items:ref Buffer(T),depth:usize)->Error!ref T {
                if depth==0 {return at(T,items,0)}
                return recursive(T,items,depth-1)
            }
            fn number(value:ref i32)->i32{return value}
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut items=try buffer.reserve(i32,mut heap,1) try buffer.push(mut items,7)
                let a=try pass(i32,at(i32,items,0))
                let alias=a
                let moved=move alias
                let b=try recursive(i32,items,3)
                assert_equal(live_allocations(),1) assert_equal(number(alias),7)
                return number(moved)+number(b)+45
            }
            export extern "C" fn probe()->i32{let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',59)

    def test_nested_mixed_arena_storage_retains_slab_and_child_domains(self):
        self.compare('''
            type Packet{bytes:Buffer(u8),number:i32}
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut outer=try arena(mut heap, 256) mut inner=try arena(mut heap, 64)
                mut items=try buffer.reserve(Packet,mut outer,1)
                mut bytes=try buffer.reserve(u8,mut inner,1)
                try buffer.push(mut bytes,7 as u8)
                try buffer.push(mut items,Packet{bytes:move bytes,number:9})
                let found=try at(Packet,items,0)
                let view=view(found.bytes)
                assert_equal(live_allocations(),4) assert_equal(view[0],7 as u8)
                arena_reset(mut outer) arena_reset(mut inner)
                assert_equal(arena_remaining(mut outer),256) assert_equal(arena_remaining(mut inner),64)
                return 61
            }
            export extern "C" fn probe()->i32{let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',61)

    def test_uninspected_wrapper_and_projected_view_block_each_arena_reset(self):
        prefix='''type Packet{bytes:Buffer(u8),number:i32}
            fn work()->Error!void {
                mut heap = system_allocator()
                mut outer=try arena(mut heap, 256) mut inner=try arena(mut heap, 64)
                mut items=try buffer.reserve(Packet,mut outer,1)
                mut bytes=try buffer.reserve(u8,mut inner,1)
                try buffer.push(mut bytes,7 as u8)
                try buffer.push(mut items,Packet{bytes:move bytes,number:9})
                let pending=at(Packet,items,0)
        '''
        for domain in ('outer','inner'):
            with self.subTest(domain=domain):
                self.reject(prefix+'arena_reset(mut '+domain+') let found=try pending assert_equal(found.number,9) return}')
                self.reject(prefix+'let found=try pending let view=view(found.bytes) arena_reset(mut '+domain+') assert_equal(view[0],7 as u8) return}')

    def test_whole_error_reference_cannot_be_stored_or_mutably_reborrowed(self):
        for source in (
            'type Stored{value:Error!ref i32}',
            'fn bad(value:mut Error!ref i32){}',
            'fn bad(value:ref ref i32){}',
        ):
            with self.subTest(source=source):self.reject(source,('E103','E120','E122','E130','E172'))

    def test_deferred_borrow_and_early_try_exit_keep_owner_until_cleanup(self):
        self.compare('''
            fn inspect(value:ref Buffer(u8)){assert_equal(value[0],7 as u8)}
            fn fail_now()->Error!void{fail Error.Expected}
            fn visit(items:ref Buffer(Buffer(u8)),trace:mut i32)->Error!void {
                let found=try at(Buffer(u8),items,0)
                defer inspect(found)
                defer assert_equal(live_allocations(),2)
                trace+=1 try fail_now() return
            }
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut items=try reserve(Buffer(u8),1)
                let bytes=try buffer.fill(mut heap,1,7 as u8) try buffer.push(mut items,move bytes)
                mut trace=0 visit(items,mut trace) catch assert(true)
                assert_equal(trace,1) return 67
            }
            export extern "C" fn probe()->i32{let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',67)

    def test_key_map_queries_end_while_stored_key_and_empty_value_borrows_live(self):
        self.compare('''
            import "core:key_map"
            fn hash(key:ref Buffer(u8))->u64{return 0}
            fn equal(a:ref Buffer(u8),b:ref Buffer(u8))->bool{return view(a)==view(b)}
            keypolicy Bytes(Buffer(u8)){hash:hash,equal:equal}
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut map=try key_map.new(Buffer(u8),Buffer(u8),Bytes,mut heap,8)
                let a=try buffer.fill(mut heap,1,1 as u8) let empty=try buffer.reserve(u8,mut heap,0)
                try key_map.add(Buffer(u8),Buffer(u8),Bytes,mut map,move a,move empty)
                let b=try buffer.fill(mut heap,1,2 as u8) let value=try buffer.fill(mut heap,1,9 as u8)
                try key_map.add(Buffer(u8),Buffer(u8),Bytes,mut map,move b,move value)
                let query=try buffer.fill(mut heap,1,1 as u8)
                let found=try key_map.get(Buffer(u8),Buffer(u8),Bytes,map,query)
                let other_query=try buffer.fill(mut heap,1,1 as u8)
                let key=try key_map.get_key_ref(Buffer(u8),Buffer(u8),Bytes,map,other_query)
                assert_equal(live_allocations(),5)
                assert_equal(found.len,0) assert_equal(key[0],1 as u8)
                let final_query=try buffer.fill(mut heap,1,1 as u8)
                let owned=try key_map.take(Buffer(u8),Buffer(u8),Bytes,mut map,final_query)
                assert_equal(owned.len,0)
                return 71
            }
            export extern "C" fn probe()->i32{let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',71)

    def test_map_missing_value_is_distinct_from_present_empty_owner(self):
        self.compare('''
            import "core:map" as core_map
            import "core:text"
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut map=try core_map.new(Buffer(u8),mut heap,8)
                let empty=try buffer.reserve(u8,mut heap,0)
                try core_map.add(Buffer(u8),mut map,[1]u8{97},move empty)
                let found=try core_map.get(Buffer(u8),map,[1]u8{97})
                let stored_key=try core_map.get_key_ref(Buffer(u8),map,[1]u8{97})
                assert_equal(found.len,0) assert_equal(stored_key,[1]u8{97})
                let missing=core_map.get(Buffer(u8),map,[1]u8{98})
                let fallback=missing catch try core_map.get(Buffer(u8),map,[1]u8{97})
                assert_equal(fallback.len,0)
                return 73
            }
            export extern "C" fn probe()->i32{let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',73)

    def test_live_map_result_blocks_rehash_set_remove_and_transfer(self):
        prefix='''import "core:map" as core_map
            fn consume(map:core_map.Map(i32)){}
            fn work()->Error!void {
                mut heap = system_allocator()
                mut map=try core_map.new(i32,mut heap,1) try core_map.add(i32,mut map,[1]u8{97},7)
                let pending=core_map.get(i32,map,[1]u8{97})
        '''
        for action in ('try core_map.add(i32,mut map,[1]u8{98},9)',
                       'try core_map.set(i32,mut map,[1]u8{97},9)',
                       'core_map.remove(i32,mut map,[1]u8{97})',
                       'try core_map.take(i32,mut map,[1]u8{97})',
                       'consume(move map)'):
            with self.subTest(action=action):
                self.reject(prefix+action+' let found=try pending return}')

    def test_key_set_query_can_drop_while_stored_key_remains_borrowed(self):
        self.compare('''
            import "core:key_set"
            import "core:key_map"
            fn hash(key:ref Buffer(u8))->u64{return 0}
            fn equal(a:ref Buffer(u8),b:ref Buffer(u8))->bool{return view(a)==view(b)}
            keypolicy Bytes(Buffer(u8)){hash:hash,equal:equal}
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut set=try key_set.new(Buffer(u8),Bytes,mut heap,8)
                let key=try buffer.fill(mut heap,1,7 as u8)
                assert(try key_set.insert(Buffer(u8),Bytes,mut set,move key))
                let query=try buffer.fill(mut heap,1,7 as u8)
                let stored=try key_set.get(Buffer(u8),Bytes,set,query)
                assert_equal(live_allocations(),3)
                assert_equal(stored[0],7 as u8)
                let again=try buffer.fill(mut heap,1,7 as u8)
                assert(key_set.remove(Buffer(u8),Bytes,mut set,again))
                return 79
            }
            export extern "C" fn probe()->i32{let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',79)

    def test_catch_union_wrapper_retains_both_possible_roots(self):
        prefix='''fn choose(a:ref Buffer(i32),b:ref Buffer(i32))->Error!ref i32 {
                return at(i32,a,9) catch try at(i32,b,0)
            }
            fn work()->Error!void {
                mut heap = system_allocator()
                mut a=try buffer.reserve(i32,mut heap,1) try buffer.push(mut a,7)
                mut b=try buffer.reserve(i32,mut heap,1) try buffer.push(mut b,9)
                let pending=choose(a,b)
        '''
        for name in ('a','b'):
            with self.subTest(root=name):
                self.reject(prefix+'try buffer.grow(mut '+name+',2) let value=try pending return}')

    def test_fixed_region_borrowed_result_cleanup_and_backing_scrub(self):
        raw='[64]u8{'+','.join(['85']*64)+'}'
        self.compare('''
            fn number(value:ref i32)->i32{return value}
            fn work()->Error!i32 {
                mut raw=BACKING mut space=try arena_from_slice(mut raw)
                mut items=try buffer.reserve(i32,mut space,1)
                try buffer.push(mut items,7)
                let value=try at(i32,items,0)
                let copied=number(value)
                arena_reset(mut space) assert_equal(arena_remaining(mut space),64)
                assert_equal(raw[0],0 as u8) assert_equal(raw[63],85 as u8)
                return copied+76
            }
            export extern "C" fn probe()->i32{let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        '''.replace('BACKING',raw),83)

    def test_whole_error_reference_has_no_pointer_comparison_or_format_contract(self):
        prefix='''fn work()->Error!void {
            mut heap = system_allocator()
            mut items=try buffer.reserve(i32,mut heap,1) try buffer.push(mut items,7)
            let pending=at(i32,items,0)
        '''
        for action in ('print(pending)','assert_equal(pending,pending)','assert(pending==pending)','assert(pending!=pending)'):
            with self.subTest(action=action):self.reject(prefix+action+' return}')

    def test_ref_identifier_is_contextual_in_ordinary_value_positions(self):
        self.compare('''
            fn identity(ref:i32)->i32{return ref}
            export extern "C" fn probe()->i32 {
                let ref=7
                print(ref)
                assert_equal(identity(ref),7)
                assert_equal(live_allocations(),0)
                return 89
            }
        ''',89)

    def test_failure_only_wrapper_is_valid_and_missing_lookup_still_pins_owner(self):
        self.compare('''
            fn absent()->Error!ref i32{fail Error.Missing}
            fn number(value:ref i32)->i32{return value}
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut items=try buffer.reserve(i32,mut heap,1) try buffer.push(mut items,7)
                let missing=absent()
                let recovered=missing catch try at(i32,items,0)
                return number(recovered)+84
            }
            export extern "C" fn probe()->i32{let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',91)
        self.reject('''fn absent()->Error!ref i32{fail Error.Missing}
            fn work()->Error!void {let missing=absent() let value=try missing return}
        ''',('E171',))
        self.reject('''fn work()->Error!void {
            mut heap = system_allocator()
            mut items=try buffer.reserve(i32,mut heap,1) try buffer.push(mut items,7)
            let missing=at(i32,items,9)
            try buffer.grow(mut items,2)
            let recovered=missing catch try at(i32,items,0)
            return
        }''')

    def test_mutable_local_reference_wrappers_are_rejected(self):
        for binding in ('mut pending=at(i32,items,0)','mut found=try at(i32,items,0)'):
            with self.subTest(binding=binding):
                self.reject('''fn work()->Error!void {
                    mut heap = system_allocator()
                    mut items=try buffer.reserve(i32,mut heap,1) try buffer.push(mut items,7)
                '''+binding+' return}',('E170',))

    def test_ref_producing_raw_array_call_is_evaluated_once_after_region_drop(self):
        raw='[64]u8{'+','.join(['85']*64)+'}'
        self.compare('''
            fn raw(data:ref [64]u8,calls:mut i32)->ref [64]u8 {
                calls+=1 return ref data
            }
            fn work()->Error!i32 {
                mut bytes=BACKING
                if true {
                    mut space=try arena_from_slice(mut bytes)
                    let allocated=try buffer.reserve(u8,mut space,1)
                    assert_equal(allocated.len,0)
                }
                mut calls=0
                let view=view(raw(bytes,mut calls))
                assert_equal(calls,1)
                assert_equal(view[0],0 as u8) assert_equal(view[63],85 as u8)
                return 97
            }
            export extern "C" fn probe()->i32{let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        '''.replace('BACKING',raw),97)

    def test_reference_layout_cleanup_and_internal_return_abi_are_nonowning(self):
        from crank_lang.frontend.frontend import Ty
        from crank_lang.semantics.ownership import owns
        from crank_lang.backends.shared.backend_layouts import BackendLayouts
        from crank_lang.backends.shared.backend_cleanup import DestructionPlans
        from crank_lang.backends.direct_wasm.wasm_abi import signature
        owner=Ty('buffer',Ty('u8'))
        reference=Ty('ref',owner)
        outcome=Ty('error',reference)
        layouts=BackendLayouts({})
        plans=DestructionPlans({})
        self.assertTrue(owns(owner,{}))
        self.assertTrue(plans.plan(owner).owns)
        for ty in (reference,outcome):
            self.assertFalse(owns(ty,{}))
            self.assertFalse(plans.plan(ty).owns)
            self.assertEqual(plans.plan(ty).actions,())
        for target,width in (('native64',8),('wasm32',4)):
            layout=layouts.layout(reference,target)
            self.assertEqual((layout.size,layout.alignment),(width,width))
            error=layouts.layout(outcome,target)
            payload=next(field.layout for field in error.fields if field.name=='value')
            self.assertEqual((payload.size,payload.alignment),(width,width))
        ir=self.compile('''error Error { Failed }
            fn lend(value:ref Buffer(u8))->ref Buffer(u8){return ref value}
            fn maybe(value:ref Buffer(u8))->Error!ref Buffer(u8){return ref value}''')
        self.assertEqual(signature(ir.functions['lend']),(('i32',),'i32'))
        self.assertEqual(signature(ir.functions['maybe']),(('i32','i32'),None))

    def test_explicit_scalar_copy_detaches_while_inferred_ref_alias_retains_root(self):
        self.compare('''
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut space=try arena(mut heap, 64) mut items=try buffer.reserve(u8,mut space,1)
                try buffer.push(mut items,7 as u8)
                let reference=try at(u8,items,0)
                let copied:u8=reference
                arena_reset(mut space)
                assert_equal(copied,7 as u8) return 101
            }
            export extern "C" fn probe()->i32{let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',101)
        self.reject('''fn work()->Error!void {
            mut heap = system_allocator()
            mut space=try arena(mut heap, 64) mut items=try buffer.reserve(u8,mut space,1)
            try buffer.push(mut items,7 as u8)
            let reference=try at(u8,items,0) let copied=reference
            arena_reset(mut space) assert_equal(copied,7 as u8) return
        }''')

    def test_returned_address_pins_its_buffer_through_all_defers(self):
        for result in ('mut u8', 'Error!mut u8'):
            for body in (
                    'defer enlarge(mut xs) return mut xs[0]',
                    'let found = view(xs) defer enlarge(mut xs) defer print(found[0]) return mut xs[0]',
                    'defer enlarge(mut xs) if xs.len > 0 { return mut xs[0] } return mut xs[1]',
                    'if xs.len > 0 { defer enlarge(mut xs) return mut xs[0] } return mut xs[1]'):
                with self.subTest(result=result, body=body):
                    self.reject('''
                        fn enlarge(xs: mut Buffer(u8)) { buffer.grow(mut xs, 1000) catch print("full") }
                        fn first(xs: mut Buffer(u8)) -> ''' + result + ' { ' + body + ' }', ('E172',))

    def test_deferred_resize_after_copy_or_failed_return_has_no_captured_address(self):
        self.compare('''
            fn enlarge(xs: mut Buffer(u8)) { buffer.grow(mut xs, 1000) catch assert(false) }
            fn copy_first(xs: mut Buffer(u8)) -> u8 {
                defer enlarge(mut xs)
                return xs[0]
            }
            fn first(xs: mut Buffer(u8), ok: bool) -> Error!mut u8 {
                if !ok {
                    defer enlarge(mut xs)
                    fail Error.Missing
                }
                defer assert_equal(xs[0], 7 as u8)
                return mut xs[0]
            }
            fn work() -> Error!i32 {
                mut heap = system_allocator()
                mut xs = try buffer.fill(mut heap, 1, 7 as u8)
                let saved = copy_first(mut xs)
                let item = mut try first(mut xs, true)
                item += 1
                let missing = mut first(mut xs, false) catch { return (xs[0] + saved) as i32 }
                return 0
            }
            export extern "C" fn probe() -> i32 {
                let n = work() catch -1
                assert_equal(live_allocations(), 0)
                return n
            }
        ''', 15)

    def test_mut_result_writes_in_place_and_pins_its_argument_until_last_use(self):
        self.compare('''
            type Pair { left: i64, right: i64 }
            fn slot(comptime T:Type, items: mut Buffer(T), index: usize) -> Error!mut T {
                if index >= items.len { fail Error.Missing }
                return mut items[index]
            }
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut items = try buffer.reserve(Pair, mut heap, 2)
                try buffer.push(mut items, Pair { left: 1, right: 2 })
                try buffer.push(mut items, Pair { left: 3, right: 4 })
                let p = mut try slot(Pair, mut items, 1)
                p.left += 10
                assert_equal(items[0].left, 1)
                p.right = p.left * 2
                items[0].right = 5
                let q = try slot(Pair, mut items, 0)
                assert_equal(q.right, 5)
                assert_equal(items[1].left + items[1].right, 39)
                let missing = slot(Pair, mut items, 5) catch |e| { return 7 }
                return 0
            }
            export extern "C" fn probe()->i32{let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''', 7)

    def test_key_map_get_or_add_grows_a_drop_value_in_place_across_rehash(self):
        self.compare('''
            import "core:key_map"
            fn hash(key:ref Buffer(u8))->u64{return key[0] as u64}
            fn equal(a:ref Buffer(u8),b:ref Buffer(u8))->bool{return view(a)==view(b)}
            keypolicy Bytes(Buffer(u8)){hash:hash,equal:equal}
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut map=try key_map.new(Buffer(u8),Buffer(u8),Bytes,mut heap,1)
                mut round: u8 = 0
                while round < 2 {
                    mut i: u8 = 0
                    while i < 20 {
                        let key=try buffer.fill(mut heap,1,i)
                        let fresh=try buffer.reserve(u8,mut heap,2)
                        let list = mut try key_map.get_or_add(Buffer(u8),Buffer(u8),Bytes,mut map,move key,move fresh)
                        try buffer.push(mut list, i + round)
                        i += 1
                    }
                    round += 1
                }
                assert_equal(key_map.len(Buffer(u8),Buffer(u8),Bytes,map),20)
                let query=try buffer.fill(mut heap,1,7 as u8)
                let found=try key_map.get(Buffer(u8),Buffer(u8),Bytes,map,query)
                assert_equal(found.len,2) assert_equal(found[1],8 as u8)
                return 73
            }
            export extern "C" fn probe()->i32{let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',73)

    def test_mut_result_caught_by_a_leaving_handler_is_written_through(self):
        self.compare('''
            fn slot(items: mut Buffer(i64), index: usize) -> Error!mut i64 {
                if index >= items.len { fail Error.Missing }
                return mut items[index]
            }
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut items = try buffer.reserve(i64, mut heap, 2)
                try buffer.push(mut items, 5 as i64)
                let first = mut slot(mut items, 0) catch { return 1 }
                first += 10
                let missing = mut slot(mut items, 3) catch |e| { return (items[0] + 60) as i32 }
                missing += 1
                return 2
            }
            export extern "C" fn probe()->i32{let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''', 75)

    DATA = '''
            enum Entry { Free, At(u32) }
            type Pair { left: u32, entry: Entry }
            type Box(comptime T: Type) { value: T }
            fn entry(items: ref [2]Entry) -> ref Entry { return ref items[0] }
            fn pair(items: ref [2]Pair) -> ref Pair { return ref items[0] }
            fn box(items: ref [2]Box(u32)) -> ref Box(u32) { return ref items[0] }
            fn owner(items: ref [2]Buffer(u8)) -> ref Buffer(u8) { return ref items[0] }
    '''

    def hint(self, function):
        from crank_lang.frontend.frontend import compile_source
        diagnostics = compile_source(program(self.DATA + function))[3]
        self.assertEqual([d.code for d in diagnostics], ["E103"])
        return diagnostics[0].hint

    def test_the_help_for_a_value_behind_a_reference_copies_it(self):
        helps = {self.hint(function) for function in (
            "fn f(items: ref [2]Entry) { let found: Entry = entry(items) }",
            "fn f(items: ref [2]Entry) -> Entry { return entry(items) }",
            "fn f(items: ref [2]Entry) { mut found = Entry.Free found = entry(items) }",
            "fn f(items: ref Buffer(Entry)) -> Entry { let found: Entry = at(Entry, items, 0) catch { return Entry.Free } return found }",
            "fn f(items: ref [2]Pair) { let found: Pair = pair(items) }",
            "fn f(items: ref [2]Box(u32)) { let found: Box(u32) = box(items) }")}
        self.assertEqual(helps, {"Declare fn copied(comptime T: Type, from: ref T) -> T { return from } "
                                 "and write copied(...) around this value."})
        declared = helps.pop().removeprefix("Declare ").split(" and write")[0]
        self.compare(self.DATA + declared + '''
            fn number(value: Entry) -> u32 { match value { Entry.Free { return 0 } Entry.At(n) { return n } } }
            fn work() -> Error!i32 {
                mut heap = system_allocator()
                mut items = try buffer.reserve(Entry, mut heap, 1)
                try buffer.push(mut items, Entry.At(7))
                let first: Entry = copied(at(Entry, items, 0) catch { return 1 })
                items[0] = Entry.At(9)
                mut pairs = [2]Pair { Pair { left: 1, entry: Entry.At(20) }, Pair { left: 2, entry: Entry.Free } }
                let second: Pair = copied(pair(pairs))
                pairs[0].entry = Entry.Free
                let third: Box(u32) = copied(box([2]Box(u32) { Box(u32) { value: 5 }, Box(u32) { value: 6 } }))
                return (number(first) + number(second.entry) + second.left + third.value) as i32
            }
            export extern "C" fn probe()->i32{let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''', 33)

    def test_no_help_where_a_copy_is_not_possible(self):
        for function in ("fn f(items: ref [2]Buffer(u8)) { let found: Buffer(u8) = owner(items) }",
                         "fn f(items: ref [2]Pair) { let found: Entry = pair(items) }",
                         "fn f(items: ref Buffer(Entry)) { let found = at(Entry, items, 0) catch Entry.Free }"):
            with self.subTest(function): self.assertEqual(self.hint(function), "")
