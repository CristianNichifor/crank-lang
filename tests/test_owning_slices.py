"""Readonly owning-element views borrow storage without becoming owners."""
import unittest
import test_arena_domains as helpers

PRELUDE='''
import "base:mem"
import "core:text"
error Error { include mem.Error, include mem.PopError, include mem.ArenaError, include text.Error, Empty = "empty", Expected = "expected" }
fn reserve(comptime T:Type,capacity:usize)->Error!Buffer(T){ mut heap = system_allocator() return try buffer_reserve(T,mut heap,capacity)}
fn reserve_in(comptime T:Type,source:mut Allocator,capacity:usize)->Error!Buffer(T){return try buffer_reserve(T,mut source,capacity)}
fn first(comptime T:Type,values:[]T)->Error!ref T {
    if values.len==0 {fail Error.Empty}
    return ref values[0]
}
'''


class OwningSliceTests(unittest.TestCase):
    compile=helpers.ArenaDomainTests.compile
    execute=helpers.ArenaDomainTests.execute
    def compare(self,source,expected):
        return helpers.ArenaDomainTests.compare(self,PRELUDE+source,expected)
    def reject(self,source,codes=('E103','E110','E120','E122','E160','E170','E171','E172')):
        from crank_lang.frontend.frontend import Fault
        with self.assertRaises(Fault) as caught:self.compile(PRELUDE+source)
        self.assertIn(caught.exception.diagnostic.code,codes)
        self.assertFalse(caught.exception.diagnostic.code.startswith('I'))

    def test_slice_descriptor_layout_and_destruction_ignore_owning_pointees(self):
        from crank_lang.frontend.frontend import Ty
        from crank_lang.semantics.ownership import owns
        from crank_lang.backends.shared.backend_cleanup import DestructionPlans
        from crank_lang.backends.shared.backend_layouts import BackendLayouts
        owner=Ty('buffer',Ty('u8'));view=Ty('slice',owner)
        plans=DestructionPlans({});layouts=BackendLayouts({})
        self.assertTrue(owns(owner,{}));self.assertTrue(plans.plan(owner).owns)
        self.assertFalse(owns(view,{}));self.assertFalse(plans.plan(view).owns)
        self.assertEqual(plans.plan(view).actions,())
        for target in ('native64','wasm32'):
            layout=layouts.layout(view,target)
            self.assertEqual((layout.size,layout.alignment,layout.offset('len')),(16,8,8))

    def test_owned_buffer_views_shared_descriptors_generic_ref_and_scalar_projection(self):
        self.compare('''
            fn relay(comptime T:Type,source:[]T)->[]T{return source}
            fn inspect(bytes:ref Buffer(u8))->usize{return bytes.len}
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut items=try reserve(Buffer(u8),2)
                let a=try buffer_fill(mut heap,1,7 as u8) let b=try buffer_fill(mut heap,2,9 as u8)
                try buffer_push(mut items,move a) try buffer_push(mut items,move b)
                let view=view(items) let copy=move view let tail=relay(Buffer(u8),copy)[1..2]
                let found=try first(Buffer(u8),tail)
                assert_equal(live_allocations(),3)
                assert_equal(view[0][0],7 as u8) assert_equal(inspect(found),2)
                assert_equal(found[1],9 as u8)
                return 43
            }
            export extern "C" fn probe()->i32{let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',43)

    def test_owning_fixed_array_iteration_and_slice_iteration_borrow_each_element(self):
        self.compare('''
            fn inspect(bytes:ref Buffer(u8))->i32{return bytes[0] as i32}
            fn work()->Error!i32 {
                mut heap = system_allocator()
                let a=try buffer_fill(mut heap,1,7 as u8) let b=try buffer_fill(mut heap,1,9 as u8)
                let array=[2]Buffer(u8){move a,move b}
                mut total=0
                for item in array {total+=inspect(item)}
                let view=view(array)
                for item in view {total+=inspect(item)}
                assert_equal(live_allocations(),2) assert_equal(view[1][0],9 as u8)
                return total+15
            }
            export extern "C" fn probe()->i32{let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',47)

    def test_computed_returned_slice_traversal_evaluates_descriptor_source_once(self):
        self.compare('''
            fn produce(source:ref Buffer(Buffer(u8)),calls:mut i32)->[]Buffer(u8){calls+=1 return view(source)}
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut items=try reserve(Buffer(u8),1)
                let bytes=try buffer_fill(mut heap,1,7 as u8) try buffer_push(mut items,move bytes)
                mut calls=0 mut total=0
                for item in produce(items,mut calls) {total+=item[0] as i32}
                assert_equal(calls,1)
                let tail=produce(items,mut calls)[0..1]
                let found=try first(Buffer(u8),tail)
                assert_equal(calls,2) assert_equal(found[0],7 as u8)
                return total+46
            }
            export extern "C" fn probe()->i32{let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',53)

    def test_mixed_domains_survive_slice_helpers_and_element_references(self):
        self.compare('''
            type Packet{bytes:Buffer(u8),number:i32}
            fn relay(values:[]Packet)->[]Packet{return values[0..values.len]}
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut outer=try arena(mut heap, 256) mut inner=try arena(mut heap, 64)
                mut items=try buffer_reserve(Packet,mut outer,1)
                mut bytes=try buffer_reserve(u8,mut inner,1) try buffer_push(mut bytes,7 as u8)
                try buffer_push(mut items,Packet{bytes:move bytes,number:9})
                let view=relay(view(items)) let element=try first(Packet,view)
                let data=view(element.bytes)
                assert_equal(live_allocations(),4) assert_equal(data[0],7 as u8)
                arena_reset(mut outer) arena_reset(mut inner)
                assert_equal(arena_remaining(mut outer),256) assert_equal(arena_remaining(mut inner),64)
                return 59
            }
            export extern "C" fn probe()->i32{let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',59)

    def test_fixed_region_parent_slab_with_hosted_child_then_scrub(self):
        raw='[128]u8{'+','.join(['85']*128)+'}'
        self.compare('''
            type Packet{bytes:Buffer(u8)}
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut raw=BACKING mut region=try arena_from_slice(mut raw)
                mut items=try buffer_reserve(Packet,mut region,1)
                let bytes=try buffer_fill(mut heap,1,7 as u8)
                try buffer_push(mut items,Packet{bytes:move bytes})
                let view=view(items) let found=try first(Packet,view)
                assert_equal(found.bytes[0],7 as u8)
                arena_reset(mut region) assert_equal(arena_remaining(mut region),128)
                assert_equal(raw[0],0 as u8) assert_equal(raw[127],85 as u8)
                return 61
            }
            export extern "C" fn probe()->i32{let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        '''.replace('BACKING',raw),61)

    def test_deferred_slice_and_try_exit_keep_original_owners_alive(self):
        self.compare('''
            fn inspect(values:[]Buffer(u8)){assert_equal(values[0][0],7 as u8)}
            fn stop()->Error!void{fail Error.Expected}
            fn visit(values:[]Buffer(u8),calls:mut i32)->Error!void {
                defer inspect(values) defer assert_equal(live_allocations(),2)
                calls+=1 try stop() return
            }
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut items=try reserve(Buffer(u8),1)
                let bytes=try buffer_fill(mut heap,1,7 as u8) try buffer_push(mut items,move bytes)
                mut calls=0 visit(view(items),mut calls) catch assert(true)
                assert_equal(calls,1) return 67
            }
            export extern "C" fn probe()->i32{let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',67)

    def test_live_slice_and_derived_reference_block_parent_relocation_and_move(self):
        prefix='''fn consume(items:Buffer(Buffer(u8))){}
            fn work()->Error!void {
                mut heap = system_allocator()
                mut items=try reserve(Buffer(u8),1)
                let bytes=try buffer_fill(mut heap,1,7 as u8) try buffer_push(mut items,move bytes)
                let view=view(items)
        '''
        for action in ('try buffer_grow(mut items,2)','consume(move items)','let removed=try buffer_pop(mut items)'):
            with self.subTest(action=action):
                self.reject(prefix+action+' assert_equal(view[0][0],7 as u8) return}')
                self.reject(prefix+'let element=try first(Buffer(u8),view) '+action+' assert_equal(element[0],7 as u8) return}')

    def test_views_cannot_copy_move_clone_or_mutate_owning_elements(self):
        prefix='''fn consume(item:Buffer(u8)){}
            fn work()->Error!void {
                mut heap = system_allocator()
                mut items=try reserve(Buffer(u8),1)
                let bytes=try buffer_fill(mut heap,1,7 as u8) try buffer_push(mut items,move bytes)
                let view=view(items)
        '''
        for action in ('let copy=view[0]','consume(move view[0])','view[0][0]=0 as u8',
                       'try buffer_grow(mut view[0],2)','try clone(mut heap, view)','try clone(mut heap, items)'):
            with self.subTest(action=action):self.reject(prefix+action+' return}')

    def test_mutable_owning_slice_authority_and_storage_remain_forbidden(self):
        for source in (
            'fn bad(values:mut []Buffer(u8)){}',
            'fn bad(values:[]Buffer(u8)){for mut value in values{}}',
            'type Stored{values:[]Buffer(u8)}',
            'fn bad(values:Buffer(Buffer(u8)))->[]Buffer(u8){return view(values)}',
            'fn bad(values:mut Buffer(Buffer(u8)))->[]Buffer(u8){return view(values)}',
        ):
            with self.subTest(source=source):self.reject(source)

    def test_fresh_owner_temporary_cannot_back_an_escaping_view(self):
        self.reject('''fn fresh()->Error!Buffer(Buffer(u8)){return reserve(Buffer(u8),1)}
            fn work()->Error!void {let view=view((try fresh())) assert_equal(view.len,0) return}''')

    def test_owning_enum_array_and_parameter_views_are_admitted_without_owner_copies(self):
        self.compare('''
            enum E{Empty,Bytes(Buffer(u8))}
            fn total(values:[]E)->i32 {
                mut sum=0
                for item in values {
                    match borrow item {E.Empty{} E.Bytes(data){sum+=data[0] as i32}}
                }
                return sum
            }
            fn work()->Error!i32 {
                mut heap = system_allocator()
                let bytes=try buffer_fill(mut heap,1,7 as u8)
                let array=[2]E{E.Empty,E.Bytes(move bytes)}
                let view=view(array)
                for item in array {
                    match borrow item {E.Empty{} E.Bytes(data){assert_equal(data[0],7 as u8)}}
                }
                assert_equal(live_allocations(),1)
                return total(view)+total(array)+57
            }
            export extern "C" fn probe()->i32{let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',71)

    def test_returned_list_slice_keeps_private_text_owners_and_forwards_element_ref(self):
        self.compare('''
            import "core:owned_list"
            fn relay(values:[]text.Text)->[]text.Text{return values}
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut texts=try owned_list.new(text.Text, mut heap)
                let a=try text.from_slice(mut heap, [1]u8{97}) let b=try text.from_slice(mut heap, [1]u8{98})
                try owned_list.push(text.Text,mut texts,move a) try owned_list.push(text.Text,mut texts,move b)
                let view=relay(owned_list.as_slice(text.Text,texts))
                let found=try first(text.Text,view)
                assert_equal(text.as_bytes(found),[1]u8{97})
                assert_equal(text.as_bytes(view[1]),[1]u8{98})
                return 73
            }
            export extern "C" fn probe()->i32{let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',73)

    def test_descriptor_move_retains_roots_and_is_not_an_owner_transfer(self):
        self.reject('''fn work()->Error!void {
            mut heap = system_allocator()
            mut items=try reserve(Buffer(u8),1)
            let bytes=try buffer_fill(mut heap,1,7 as u8) try buffer_push(mut items,move bytes)
            let view=view(items) let moved=move view
            try buffer_grow(mut items,2) assert_equal(moved[0][0],7 as u8) return
        }''')

    def test_inner_views_ranges_and_for_aliases_never_grant_redirected_mutation(self):
        for source in (
            'fn bad(target:mut []u8,items:[]Buffer(u8)){target=view(items[0]) target[0]=0 as u8}',
            'fn bad(target:mut []u8,items:[]Buffer(u8)){target=items[0][0..1] target[0]=0 as u8}',
            'fn bytes(item:ref Buffer(u8))->[]u8{return view(item)} fn bad(target:mut []u8,items:[]Buffer(u8)){target=bytes(items[0]) target[0]=0 as u8}',
            'fn bad(target:mut []u8,items:[]Buffer(u8)){for item in items{target=view(item) target[0]=0 as u8}}',
        ):
            with self.subTest(source=source[:60]):self.reject(source)

    def test_existing_mutable_owning_buffer_iteration_remains_supported(self):
        self.compare('''
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut items=try reserve(Buffer(u8),1)
                let bytes=try buffer_fill(mut heap,1,7 as u8) try buffer_push(mut items,move bytes)
                for mut item in items {item[0]=9 as u8}
                assert_equal(items[0][0],9 as u8) return 79
            }
            export extern "C" fn probe()->i32{let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',79)

    def test_child_arena_reset_is_blocked_by_returned_owning_slice_and_inner_view(self):
        prefix='''type Packet{bytes:Buffer(u8),number:i32}
            fn relay(values:[]Packet)->[]Packet{return values[0..values.len]}
            fn work()->Error!void {
                mut heap = system_allocator()
                mut outer=try arena(mut heap, 256) mut inner=try arena(mut heap, 64)
                mut items=try buffer_reserve(Packet,mut outer,1)
                mut bytes=try buffer_reserve(u8,mut inner,1) try buffer_push(mut bytes,7 as u8)
                try buffer_push(mut items,Packet{bytes:move bytes,number:9})
                let view=relay(view(items))
        '''
        self.reject(prefix+'arena_reset(mut inner) assert_equal(view[0].number,9) return}')
        self.reject(prefix+'let data=view(view[0].bytes) arena_reset(mut inner) assert_equal(data[0],7 as u8) return}')
        self.reject(prefix+'let found=try first(Packet,view) arena_reset(mut inner) assert_equal(found.bytes[0],7 as u8) return}')
