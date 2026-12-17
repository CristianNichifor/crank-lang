"""Returned readonly slices retain their ref owners without copying ownership."""
from pathlib import Path
import tempfile
import unittest
from tools.checks.conformance import checked
from crank_lang.frontend.frontend import Fault
import test_arena_domains as helpers

PACKETS = '''module packets
pub type Packet {private bytes:Buffer(u8)}
export fn make(data:Buffer(u8))->Packet {return Packet{bytes:move data}}
export fn bytes(packet:ref Packet)->[]u8 {return view(packet.bytes)}
'''


class RefReturnViewTests(unittest.TestCase):
    execute=helpers.ArenaDomainTests.execute
    compare=helpers.ArenaDomainTests.compare
    def compile(self,source):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            (root/'packets.crk').write_text(PACKETS)
            path=root/'probe.crk';path.write_text(source)
            return checked(path)

    def reject(self,source,codes=('E171','E172','E122','E160')):
        with self.assertRaises(Fault) as caught:self.compile(source)
        self.assertIn(caught.exception.diagnostic.code,codes)
        return caught.exception.diagnostic

    def test_private_ref_helper_chains_shared_borrows_and_branch_union(self):
        self.compare('''
            import "base:mem"
            error Error { include mem.ArenaError }
            import packets.{Packet,make,bytes}
            fn relay(packet:ref Packet)->[]u8 {return bytes(packet)}
            fn choose(a:ref Packet,b:ref Packet,left:bool)->[]u8 {
                if left {return relay(a)} return relay(b)
            }
            fn work()->Error!i32 {
                mut heap = system_allocator()
                let a0=try buffer.fill(mut heap,2,7 as u8) let a=make(move a0)
                let b0=try buffer.fill(mut heap,3,9 as u8) let b=make(move b0)
                let first=relay(a) let second=bytes(a)
                let left=choose(a,b,true) let right=choose(a,b,false)
                assert_equal(live_allocations(),2)
                assert_equal(first[0],7 as u8) assert_equal(second[1],7 as u8)
                assert_equal(left.len,2) assert_equal(right[2],9 as u8)
                return 43
            }
            export extern "C" fn probe()->i32 {let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',43)

    def test_arena_field_backing_and_post_last_use_reset(self):
        self.compare('''
            import "base:mem"
            error Error { include mem.ArenaError }
            import packets.{Packet,make,bytes}
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut space=try arena(mut heap, 96)
                mut storage=try buffer.reserve(u8,mut space,2)
                try buffer.push(mut storage,7 as u8) try buffer.push(mut storage,8 as u8)
                let packet=make(move storage)
                let view=bytes(packet)
                assert_equal(live_allocations(),2)
                assert_equal(view[0],7 as u8) assert_equal(view[1],8 as u8)
                arena_reset(mut space)
                assert_equal(arena_remaining(mut space),96)
                return 47
            }
            export extern "C" fn probe()->i32 {let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',47)

    def test_ref_view_defers_try_and_owning_iteration_pin_original_roots(self):
        self.compare('''
            import "base:mem"
            error Error { include mem.Error, Expected = "expected" }
            import packets.{Packet,make,bytes}
            fn relay(packet:ref Packet)->[]u8 {return bytes(packet)}
            fn fail_now()->Error!void {fail Error.Expected}
            fn visit(packet:ref Packet,trace:mut i32)->Error!void {
                let view=relay(packet)
                defer assert_equal(view[0],6 as u8)
                defer assert_equal(live_allocations(),2)
                trace+=1 try fail_now() return
            }
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut packets=try buffer.reserve(Packet,mut heap,1)
                let data=try buffer.fill(mut heap,1,6 as u8) let packet=make(move data)
                try buffer.push(mut packets,move packet)
                mut trace=0
                for item in packets {visit(item,mut trace) catch assert(true)}
                assert_equal(trace,1) assert_equal(packets.len,1)
                return 53
            }
            export extern "C" fn probe()->i32 {let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',53)

    def test_live_returned_view_blocks_owner_mutations_moves_and_resets(self):
        prefix='''import "base:mem"
error Error { include mem.ArenaError, include mem.Error }
fn lend(bytes:ref Buffer(u8))->[]u8 {return view(bytes)}
            fn consume(bytes:Buffer(u8)){}
            fn work()->Error!void {
                mut heap = system_allocator()
                mut space=try arena(mut heap, 128) mut bytes=try buffer.reserve(u8,mut space,2)
                try buffer.push(mut bytes,7 as u8) let borrowed=lend(bytes)
        '''
        for action in ('try buffer.grow(mut bytes,4)','bytes[0]=1 as u8','consume(move bytes)','arena_reset(mut space)'):
            with self.subTest(action=action):
                self.reject(prefix+action+' assert_equal(borrowed[0],7 as u8) return}')

    def test_branch_union_pins_both_possible_owner_roots(self):
        prefix='''import "base:mem"
error Error { include mem.Error }
fn choose(a:ref Buffer(u8),b:ref Buffer(u8),left:bool)->[]u8 {
                if left {return view(a)} return view(b)
            }
            fn work()->Error!void {
                mut heap = system_allocator()
                mut a=try buffer.fill(mut heap,1,7 as u8) mut b=try buffer.fill(mut heap,1,9 as u8)
                let borrowed=choose(a,b,true)
        '''
        for owner in ('a','b'):
            with self.subTest(owner=owner):
                self.reject(prefix+'try buffer.grow(mut '+owner+',2) assert_equal(borrowed[0],7 as u8) return}')

    def test_owned_local_fresh_mutable_by_value_and_temporary_backing_cannot_escape(self):
        for source in (
            'fn bad()->[]u8 {let b=[1]u8{7} return view(b)}',
            'import "base:mem"\nerror Error { include mem.Error }\nfn bad()->Error![]u8 { mut heap = system_allocator() let b=try buffer.fill(mut heap,1,7 as u8) return view(b)}',
            'fn bad(b:Buffer(u8))->[]u8 {return view(b)}',
            'fn bad(b:mut Buffer(u8))->[]u8 {return view(b)}',
            'fn bad(b:ref [1]u8)->[]u8 {let local=b return view(local)}',
            'fn lend(b:ref [1]u8)->[]u8{return view(b)} fn main(){let v=lend([1]u8{7}) assert_equal(v[0],7 as u8)}',
        ):
            with self.subTest(source=source[:60]):self.reject(source,('E171','E172','E122','E160','E103','E120'))

    def test_private_owner_field_stays_private_and_returning_owner_stays_forbidden(self):
        self.reject('import packets.{Packet}\nfn bad(packet:ref Packet)->[]u8{return view(packet.bytes)}',('E206',))
        self.reject('fn bad(bytes:ref Buffer(u8))->Buffer(u8){return bytes}',('E122','E160'))

    def test_stable_copyable_record_ref_array_field_and_empty_view(self):
        self.compare('''
            type Plain{data:[2]u8}
            fn data(record:ref Plain)->[]u8 {return view(record.data)}
            fn empty(record:ref Plain)->[]u8 {return data(record)[2..2]}
            export extern "C" fn probe()->i32 {
                let record=Plain{data:[2]u8{4,5}}
                let view=data(record) let zero=empty(record)
                assert_equal(view[1],5 as u8) assert_equal(zero.len,0)
                assert_equal(live_allocations(),0) return 59
            }
        ''',59)

    def test_copyable_record_temporary_returned_backing_is_rejected(self):
        self.reject('''type Plain{data:[1]u8}
            fn data(record:ref Plain)->[]u8 {return view(record.data)}
            fn main(){let view=data(Plain{data:[1]u8{7}}) assert_equal(view[0],7 as u8)}
        ''')

    def test_returned_view_pins_fixed_backing_lease_and_rejects_reset(self):
        raw='[64]u8{'+','.join(['85']*64)+'}'
        prefix='''import "base:mem"
error Error { include mem.ArenaError, include mem.Error }
fn lend(bytes:ref Buffer(u8))->[]u8{return view(bytes)}
            fn work()->Error!void {
                mut raw=BACKING mut space=try arena_from_slice(mut raw)
                mut bytes=try buffer.reserve(u8,mut space,1)
                try buffer.push(mut bytes,7 as u8)
                let view=lend(bytes)
        '''.replace('BACKING',raw)
        for action in ('arena_reset(mut space)','raw[63]=0 as u8'):
            with self.subTest(action=action):
                self.reject(prefix+action+' assert_equal(view[0],7 as u8) return}')

    def test_conflicting_later_call_operand_and_deferred_view_keep_loan(self):
        for middle in ('observe(lend(bytes),change(mut bytes))',
                       'let saved=lend(bytes) defer inspect(saved) try buffer.grow(mut bytes,2)'):
            self.reject('''import "base:mem"
error Error { include mem.Error }
fn lend(bytes:ref Buffer(u8))->[]u8{return view(bytes)}
                fn inspect(view:[]u8){assert_equal(view[0],7 as u8)}
                fn observe(view:[]u8,n:usize){assert_equal(view.len,n)}
                fn change(bytes:mut Buffer(u8))->usize {bytes[0]=1 as u8 return bytes.len}
                fn work()->Error!void { mut heap = system_allocator() mut bytes=try buffer.fill(mut heap,1,7 as u8)
            '''+middle+' return}')

    def test_returned_view_cannot_borrow_implicit_adaptation_storage(self):
        self.reject('''error Error { Failed }
            fn lend(data:ref [2]Error!u8)->[]Error!u8{return view(data)}
            fn main(){let source=[2]u8{4,5} let view=lend(source) assert_equal(view.len,2)}
        ''',('E103','E171','E172'))

    def test_core_text_readonly_bytes_shared_with_owning_list_iteration(self):
        self.compare('''
            import "base:mem"
            error Error { include mem.Error, include core_text.Error }
            import "core:text" as core_text
            import "core:owned_list"
            fn relay(text:ref core_text.Text)->[]u8 {return core_text.as_bytes(text)}
            fn work()->Error!i32 {
                mut heap = system_allocator()
                let a=try core_text.from_slice(mut heap, [2]u8{104,105})
                let left=core_text.as_bytes(a) let right=relay(a)
                assert_equal(left,right)
                mut texts=try owned_list.new(core_text.Text, mut heap)
                try owned_list.push(core_text.Text,mut texts,move a)
                assert_equal(owned_list.len(core_text.Text,texts),1)
                for item in texts.storage {assert_equal(relay(item),[2]u8{104,105})}
                return 61
            }
            export extern "C" fn probe()->i32 {let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',61)

    def test_ref_record_element_view_keeps_arena_slab_dependency(self):
        self.compare('''import "base:mem"
error Error { include mem.ArenaError, include mem.Error }
type Plain{data:[2]u8}
            fn data(record:ref Plain)->[]u8 {return view(record.data)}
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut space=try arena(mut heap, 96)
                mut storage=try buffer.reserve(Plain,mut space,1)
                try buffer.push(mut storage,Plain{data:[2]u8{7,8}})
                let view=data(storage[0])
                assert_equal(live_allocations(),2) assert_equal(view[1],8 as u8)
                arena_reset(mut space)
                assert_equal(arena_remaining(mut space),96)
                return 67
            }
            export extern "C" fn probe()->i32 {let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',67)
        self.reject('''import "base:mem"
error Error { include mem.ArenaError, include mem.Error }
type Plain{data:[2]u8}
            fn data(record:ref Plain)->[]u8 {return view(record.data)}
            fn work()->Error!void {
                mut heap = system_allocator()
                mut space=try arena(mut heap, 96) mut storage=try buffer.reserve(Plain,mut space,1)
                try buffer.push(mut storage,Plain{data:[2]u8{7,8}})
                let view=data(storage[0])
                arena_reset(mut space) assert_equal(view[1],8 as u8) return
            }
        ''')

    def test_fixed_region_private_ref_view_then_drop_restores_raw_backing_access(self):
        raw='[64]u8{'+','.join(['85']*64)+'}'
        self.compare('''
            import packets.{Packet,make,bytes}
            import "base:mem"
            error Error { include mem.ArenaError }
            fn work()->Error!i32 {
                mut raw=BACKING mut space=try arena_from_slice(mut raw)
                mut storage=try buffer.reserve(u8,mut space,1)
                try buffer.push(mut storage,7 as u8)
                let packet=make(move storage) let view=bytes(packet)
                assert_equal(view[0],7 as u8)
                arena_reset(mut space) assert_equal(arena_remaining(mut space),64)
                assert_equal(raw[0],0 as u8) assert_equal(raw[63],85 as u8)
                return 71
            }
            export extern "C" fn probe()->i32 {let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        '''.replace('BACKING',raw),71)

    def test_returned_slice_remains_readonly_and_nonstorable(self):
        self.reject('''import "base:mem"
error Error { include mem.Error }
fn lend(data:ref Buffer(u8))->[]u8{return view(data)}
            fn work()->Error!void { mut heap = system_allocator() let data=try buffer.fill(mut heap,1,7 as u8)
                let view=lend(data) view[0]=0 as u8 return}
        ''',('E110','E172'))
        self.reject('type Stored{view:[2][]u8}',('E120',))
        self.reject('import "base:mem"\nerror Error { include mem.Error }\nfn bad()->Error![]u8 { mut heap = system_allocator() let b=try buffer.fill(mut heap,1,7 as u8) return view(b)}',('E171',))
        self.reject('''import "base:mem"
error Error { include mem.Error }
fn lend(data:ref Buffer(u8))->Error![]u8{return view(data)}
            fn work()->Error!void { mut heap = system_allocator() mut data=try buffer.fill(mut heap,1,7 as u8) let view=try lend(data)
                try buffer.push(mut data,1 as u8) assert_equal(view[0],7 as u8) return}
        ''',('E172',))

    def test_fallible_view_result_keeps_its_parameter_origin(self):
        self.compare('''
            import "base:mem"
            error Error { include mem.Error, NoView = "no view" }
            fn lend(data:ref Buffer(u8),fails:bool)->Error![]u8 {
                if fails {fail Error.NoView}
                return view(data)
            }
            fn work()->Error!i32 {
                mut heap = system_allocator()
                let data=try buffer.fill(mut heap,2,7 as u8)
                let view=try lend(data,false)
                let fallback=lend(data,true) catch view(data)[1..2]
                assert_equal(fallback.len,1)
                return view[0] as i32
            }
            export extern "C" fn probe()->i32 {let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',7)
