"""Independent semantics for immediate try(buffer.push) lowering."""
import unittest
from functools import partial
from unittest.mock import patch
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
import test_arena_domains as helpers


class DirectTryPushContractTests(unittest.TestCase):
    compile = helpers.ArenaDomainTests.compile
    def compare(self,source,expected,*,fuse=True):
        helper='import "base:mem"\nerror Error { include mem.Error, include mem.ArenaError, OfferedFailed = "offered failed" }\nfn reserve(comptime T:Type,cap:usize)->Error!Buffer(T){ mut heap = system_allocator() return try buffer.reserve(T,mut heap,cap)} fn reserve_in(comptime T:Type,a:mut Allocator,cap:usize)->Error!Buffer(T){return try buffer.reserve(T,mut a,cap)}'
        # Only the Direct emitter receives this experimental option; native and
        # Clang remain independent semantic controls.
        with patch.object(helpers,'build_direct',partial(build_direct,fuse_try_push=fuse)):
            return helpers.ArenaDomainTests.compare(self,helper+source,expected)
    execute = helpers.ArenaDomainTests.execute

    def test_success_destination_and_item_evaluate_once_in_order(self):
        self.compare('''
            context Counter{trace:mut i32}
            fn index()->usize using Counter {context.trace=context.trace*10+1 return 0}
            fn item()->u8 using Counter {context.trace=context.trace*10+2 return 9 as u8}
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut sinks=try reserve(Buffer(u8),1)
                let inner=try buffer.reserve(u8,mut heap,1)
                try buffer.push(mut sinks,move inner)
                with Counter=Counter{trace:0} {
                    try buffer.push(mut sinks[index()],item())
                    assert_equal(context.trace,12)
                }
                assert_equal(sinks[0].len,1) assert_equal(sinks[0][0],9 as u8)
                return 53
            }
            export extern "C" fn probe()->i32 {let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',53)

    def test_refused_push_destroys_offered_owner_and_unwinds_nested_result_and_defers(self):
        self.compare('''
            type Packet{bytes:Buffer(u8),number:i32}
            fn digit(trace:mut i32,n:i32){trace=trace*10+n}
            fn produce(trace:mut i32)->Error!Packet {
                mut heap = system_allocator()
                defer digit(mut trace,9)
                let retained=try buffer.fill(mut heap,1,4 as u8)
                defer assert_equal(retained[0],4 as u8)
                // Its header takes 16 of the 32 bytes, so nothing can grow.
                mut space=try arena(mut heap, 32)
                mut sink=try reserve_in(Buffer(u8),mut space,0)
                let offered=try buffer.fill(mut heap,1,8 as u8)
                if true {
                    defer digit(mut trace,2)
                    try buffer.push(mut sink,move offered)
                    assert(false)
                }
                return Packet{bytes:try buffer.fill(mut heap,1,0 as u8),number:0}
            }
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut trace=0
                let recovered=produce(mut trace) catch Packet{bytes:try buffer.fill(mut heap,1,7 as u8),number:11}
                assert_equal(trace,29) assert_equal(recovered.bytes[0],7 as u8)
                assert_equal(recovered.number,11)
                return 59
            }
            export extern "C" fn probe()->i32 {let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',59)

    def test_fallible_offered_value_exits_before_push_and_runs_defers(self):
        self.compare('''
            fn digit(trace:mut i32,n:i32){trace=trace*10+n}
            fn offered(trace:mut i32)->Error!Buffer(u8) {digit(mut trace,1) fail Error.OfferedFailed}
            fn produce(trace:mut i32)->Error!Buffer(u8) {
                mut heap = system_allocator()
                mut sink=try reserve(Buffer(u8),1)
                defer digit(mut trace,9)
                try buffer.push(mut sink,try offered(mut trace))
                return try buffer.fill(mut heap,1,0 as u8)
            }
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut trace=0
                let value=produce(mut trace) catch try buffer.fill(mut heap,1,3 as u8)
                assert_equal(trace,19)
                return 61
            }
            export extern "C" fn probe()->i32 {let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',61)

    def test_nonimmediate_error_value_and_catch_paths_remain_ordinary(self):
        self.compare('''
            fn work()->Error!i32 {
                mut heap = system_allocator()
                // Its header takes 16 of the 32 bytes, so nothing can grow.
                mut space=try arena(mut heap, 32)
                mut sink=try reserve_in(Buffer(u8),mut space,0)
                let first=try buffer.fill(mut heap,1,2 as u8)
                let result=buffer.push(mut sink,move first)
                mut caught=false
                result catch assert(true)
                let second=try buffer.fill(mut heap,1,3 as u8)
                buffer.push(mut sink,move second) catch assert(true)
                assert_equal(sink.len,0)
                return 67
            }
            export extern "C" fn probe()->i32 {let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',67)

    def test_refused_push_mixed_domain_owner_is_destroyed_before_defer_observes_live_count(self):
        self.compare('''
            fn produce()->Error!i32 {
                mut heap = system_allocator()
                mut space=try arena(mut heap, 32)
                mut sink=try reserve_in(Buffer(u8),mut space,0)
                defer assert_equal(live_allocations(),2)
                let offered=try buffer.fill(mut heap,1,8 as u8)
                try buffer.push(mut sink,move offered)
                return -1
            }
            export extern "C" fn probe()->i32 {
                let n=produce() catch 71
                assert_equal(live_allocations(),0)
                return n
            }
        ''',71)

    def test_default_path_keeps_ordinary_result_and_error_semantics(self):
        self.compare('''fn work()->Error!i32 {
            mut heap = system_allocator()
            mut space=try arena(mut heap, 32)
            mut sink=try buffer.reserve(u8,mut space,1)
            try buffer.push(mut sink,7 as u8)
            let failed=buffer.push(mut sink,8 as u8)
            failed catch assert(true)
            assert_equal(sink[0],7 as u8)
            return 73
        }
        export extern "C" fn probe()->i32 {let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        ''',73,fuse=False)
