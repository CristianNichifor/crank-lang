"""Independent nested ownership and interprocedural arena provenance tests."""
import unittest
from crank_lang.frontend.frontend import Fault
import test_arena_domains as helpers


class NestedArenaDomainTests(unittest.TestCase):
    compile = helpers.ArenaDomainTests.compile
    reject = helpers.ArenaDomainTests.reject
    compare = helpers.ArenaDomainTests.compare
    execute = helpers.ArenaDomainTests.execute

    def test_fill_still_rejects_repeated_owning_elements(self):
        for declaration, value in (
            ('type Box { bytes:Buffer(u8) }', 'Box{bytes:try buffer(u8, mut heap,1)}'),
            ('enum Choice {Empty,Owned(Buffer(u8))}', 'Choice.Empty'),
            ('', 'try buffer(u8, mut heap,1)'),
        ):
            with self.subTest(value=value), self.assertRaises(Fault) as caught:
                self.compile(declaration+'\nimport "base:mem"\nerror Error { include mem.Error }\nfn main()->Error!void {mut heap=system_allocator() let rows=try buffer_fill(mut heap,2,'+value+') print(rows.len) return}')
            self.assertEqual(caught.exception.diagnostic.code, 'E122')

    def test_default_child_can_outlive_arena_container(self):
        self.compare('''
            import "base:mem"
            error Error { include mem.ArenaError, include mem.Error, include mem.PopError }
            type Box { bytes:Buffer(u8) }
            fn detached()->Error!Buffer(u8) {
                mut heap = system_allocator()
                mut space=try arena(mut heap, 256)
                mut rows=try buffer_reserve(Box,mut space,1)
                let child=try buffer_fill(mut heap,1,9 as u8)
                try buffer_push(mut rows,Box{bytes:move child})
                let Box{bytes:result}=try buffer_pop(mut rows)
                return move result
            }
            fn work()->Error!i32 { let child=try detached() return child[0] as i32 }
            export extern "C" fn probe()->i32 { let n=work() catch -1 assert_equal(live_allocations(),0) return n }
        ''',9)

    def test_child_from_other_arena_keeps_only_its_domain(self):
        self.compare('''
            import "base:mem"
            error Error { include mem.ArenaError, include mem.Error, include mem.PopError }
            type Box { bytes:Buffer(u8) }
            fn detached(source:mut Arena)->Error!Buffer(u8) {
                mut heap = system_allocator()
                mut temporary=try arena(mut heap, 256)
                mut rows=try buffer_reserve(Box,mut temporary,1)
                mut child=try buffer_reserve(u8,mut source,1)
                try buffer_push(mut child,31 as u8)
                try buffer_push(mut rows,Box{bytes:move child})
                let Box{bytes:result}=try buffer_pop(mut rows)
                return move result
            }
            fn work()->Error!i32 { mut heap = system_allocator() mut source=try arena(mut heap, 64) let child=try detached(mut source) return child[0] as i32 }
            export extern "C" fn probe()->i32 { let n=work() catch -1 assert_equal(live_allocations(),0) return n }
        ''',31)

    def test_generic_identity_preserves_root(self):
        self.compare('''
            import "base:mem"
            error Error { include mem.ArenaError, include mem.Error }
            fn identity(comptime T:Type, b:Buffer(T))->Buffer(T) { return move b }
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut space=try arena(mut heap, 64)
                mut child=try buffer_reserve(u8,mut space,1)
                try buffer_push(mut child,27 as u8)
                let result=identity(u8,move child)
                return result[0] as i32
            }
            export extern "C" fn probe()->i32 { let n=work() catch -1 assert_equal(live_allocations(),0) return n }
        ''',27)
        self.reject('''
            import "base:mem"
            error Error { include mem.ArenaError, include mem.Error }
            fn identity(comptime T:Type,b:Buffer(T))->Buffer(T) { return move b }
            fn leak()->Error!Buffer(u8) {
                mut heap = system_allocator()
                mut space=try arena(mut heap, 64)
                return identity(u8,try buffer_reserve(u8,mut space,1))
            }
        ''')

    def test_local_domain_cannot_escape_through_mutable_parameter(self):
        self.reject('''
            import "base:mem"
            error Error { include mem.ArenaError, include mem.Error }
            type Box { bytes:Buffer(u8) }
            fn stash(dst:mut Buffer(Box))->Error!void {
                mut heap = system_allocator()
                mut space=try arena(mut heap, 64)
                let bytes=try buffer_reserve(u8,mut space,1)
                try buffer_push(mut dst,Box{bytes:move bytes})
                return
            }
        ''')

    def test_caller_store_order_and_error_effects(self):
        helper='''import "base:mem"
error Error { include mem.ArenaError, include mem.Error, AfterStore = "after store" }
type Box { bytes:Buffer(u8) }
            fn stash(dst:mut Buffer(Box),bytes:Buffer(u8))->Error!void {
                try buffer_push(mut dst,Box{bytes:move bytes})
                fail Error.AfterStore
            }
        '''
        self.reject(helper+'''
            fn main()->Error!void {
                mut heap = system_allocator()
                mut dst=try buffer_reserve(Box,mut heap,1)
                mut space=try arena(mut heap, 64)
                let bytes=try buffer_reserve(u8,mut space,1)
                stash(mut dst,move bytes) catch assert(true)
                print(dst.len)
                return
            }
        ''')
        self.reject(helper+'''
            fn main()->Error!void {
                mut heap = system_allocator()
                mut space=try arena(mut heap, 64)
                mut dst=try buffer_reserve(Box,mut heap,1)
                let bytes=try buffer_reserve(u8,mut space,1)
                stash(mut dst,move bytes) catch assert(true)
                arena_reset(mut space)
                print(dst.len)
                return
            }
        ''')

    def test_hidden_rooted_defer_is_not_lost_at_call(self):
        self.reject('''
            import "base:mem"
            error Error { include mem.ArenaError, include mem.Error }
            fn later(bytes:Buffer(u8)) { defer print(bytes.len) }
            fn main()->Error!void {
                mut heap = system_allocator()
                mut space=try arena(mut heap, 64)
                later(try buffer_reserve(u8,mut space,1))
                return
            }
        ''')

    def test_nested_error_and_enum_wrappers_preserve_roots(self):
        for source in (
            """import "base:mem"
            error Error { include mem.ArenaError }
            type Box{item:Error!Error!Buffer(u8)}
            fn leak()->Error!Buffer(u8) {
                mut heap = system_allocator()
                mut a=try arena(mut heap, 64)
                let b=try buffer_reserve(u8,mut a,1)
                let box=Box{item:move b}
                let Box{item:x}=move box
                return try try move x
            }""",
            """import "base:mem"
            error Error { include mem.ArenaError }
            enum Choice{Value(Error!Buffer(u8))}
            fn leak()->Error!Buffer(u8) {
                mut heap = system_allocator()
                mut a=try arena(mut heap, 64)
                let b=try buffer_reserve(u8,mut a,0)
                let e=Choice.Value(move b)
                match move e {Choice.Value(x){return try move x}}
            }""",
        ):
            with self.subTest(source=source):
                self.reject(source)

    def test_deferred_store_sees_roots_acquired_after_registration(self):
        self.reject("""
            import "base:mem"
            error Error { include mem.ArenaError, include mem.Error }
            type Box{bytes:Buffer(u8)}
            fn publish(dst:mut Buffer(Box),src:mut Buffer(Box)) {
                let item=buffer_swap_remove(mut src,0)
                buffer_push(mut dst,move item) catch assert(false)
            }
            fn leak(dst:mut Buffer(Box))->Error!void {
                mut heap = system_allocator()
                mut a=try arena(mut heap, 64)
                mut src=try buffer_reserve(Box,mut heap,1)
                defer publish(mut dst,mut src)
                let b=try buffer_reserve(u8,mut a,1)
                try buffer_push(mut src,Box{bytes:move b})
                return
            }
        """)

    def test_repeated_loop_condition_propagates_store_effects(self):
        self.reject("""
            import "base:mem"
            error Error { include mem.ArenaError, include mem.Error }
            type Box{bytes:Buffer(u8)}
            fn shift(dst:mut Buffer(Box),src:mut Buffer(Box))->bool {
                if src.len>0 {
                    let item=buffer_swap_remove(mut src,0)
                    buffer_push(mut dst,move item) catch assert(false)
                }
                return true
            }
            fn leak(dst:mut Buffer(Box))->Error!void {
                mut heap = system_allocator()
                mut a=try arena(mut heap, 64)
                mut src=try buffer_reserve(Box,mut heap,1)
                mut n=0
                while n<2 and shift(mut dst,mut src) {
                    let b=try buffer_reserve(u8,mut a,1)
                    try buffer_push(mut src,Box{bytes:move b})
                    n+=1
                }
                return
            }
        """)

    def test_mutable_iteration_store_targets_parent_container(self):
        self.reject("""
            import "base:mem"
            error Error { include mem.Error, include mem.ArenaError }
            type Box{bytes:Buffer(u8)}
            type Row{slots:Buffer(Box)}
            fn stash(rows:mut Buffer(Row),a:mut Arena)->Error!void {
                for mut row in rows {
                    let bytes=try buffer_reserve(u8,mut a,1)
                    try buffer_push(mut row.slots,Box{bytes:move bytes})
                }
                return
            }
            fn main()->Error!void {
                mut heap = system_allocator()
                mut rows=try buffer_reserve(Row,mut heap,1)
                try buffer_push(mut rows,Row{slots:try buffer_reserve(Box,mut heap,1)})
                mut a=try arena(mut heap, 64)
                try stash(mut rows,mut a)
                print(rows.len)
                return
            }
        """)

    def test_scalar_copy_has_no_backing_dependency(self):
        self.compare("""
            import "base:mem"
            error Error { include mem.ArenaError, include mem.Error }
            fn copy(x:mut u8)->u8 { let n=x defer assert(n==7) return n }
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut a=try arena(mut heap, 64)
                mut b=try buffer_reserve(u8,mut a,1)
                try buffer_push(mut b,7 as u8)
                return copy(mut b[0]) as i32
            }
            export extern "C" fn probe()->i32 {let n=work() catch -1 assert_equal(live_allocations(),0) return n}
        """,7)

    def test_arena_list_growth_extraction_and_text(self):
        self.compare('''
            import "base:mem"
            error Error { include mem.Error, include mem.PopError, include core_text.Error, include mem.ArenaError }
            import "core:owned_list"
            import "core:text" as core_text
            fn work()->Error!i32 {
                mut heap = system_allocator()
                mut space=try arena(mut heap, 4096)
                mut rows=try owned_list.new(Buffer(u8),mut space)
                mut child=try buffer_reserve(u8,mut space,1)
                try buffer_push(mut child,7 as u8)
                try owned_list.push(Buffer(u8),mut rows,move child)
                let previous=owned_list.replace(Buffer(u8),mut rows,0,try buffer_fill(mut heap,1,13 as u8))
                let n=previous[0] as i32
                let last=try owned_list.pop(Buffer(u8),mut rows)
                let text=try core_text.from_slice(mut space,[2]u8{65,66})
                let bytes=core_text.into_bytes(move text)
                return n+last[0] as i32+bytes[1] as i32
            }
            export extern "C" fn probe()->i32 { let n=work() catch -1 assert_equal(live_allocations(),0) return n }
        ''',86,pages=4)


if __name__=='__main__': unittest.main()
