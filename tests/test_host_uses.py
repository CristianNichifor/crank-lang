"""Named host uses and their call chains, the report of crank effects."""
from pathlib import Path
import tempfile
import unittest

from crank_lang.semantics.host_uses import HOST_FUNCTIONS, NAMES, compute_host_uses
from tools.checks.conformance import checked


class HostUsesTests(unittest.TestCase):
    def uses(self, source):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'program.crk'
            path.write_text(source)
            return compute_host_uses(checked(path))

    def test_every_host_function_has_a_name(self):
        from crank_lang.backends.direct_wasm.direct_wasm import IO_INTRINSICS
        from crank_lang.backends.shared.resource_profile import _HOST_INTRINSICS
        from crank_lang.semantics.function_effects import _IO
        self.assertEqual((_HOST_INTRINSICS | set(IO_INTRINSICS) | _IO - {'IO'}) - HOST_FUNCTIONS.keys(), set())
        self.assertLessEqual(set(HOST_FUNCTIONS.values()), set(NAMES))

    def test_drop_task_and_generic_code(self):
        uses = self.uses('''error Error { include task.Error }

            import "base:cleanup"
            type Noisy {id:i32}
            impl cleanup.Cleanup for Noisy {fn cleanup(self:mut Self) {print(self.id)}}
            type Box(comptime T:Type) {value:T}
            fn leaf()->i32 {let b=Box(Noisy) {value:Noisy {id:1}} return b.value.id}
            fn spawns()->Error!void {
                try task_scope tasks=task.scope(task.sequential(),task.Policy.join_all) {
                    let a=try spawn tasks, leaf()
                }
            }
            trait Show {fn show(self:Self)->i32}
            impl Show for i32 {fn show(self:i32)->i32 {print(self) return self}}
            fn shown(comptime T:Type,value:T)->i32 where T:Show {return Show.show(value)}
            fn chooses()->i32 {return shown(i32,4)}
            fn pure(x:i32)->i32 {return x+1}
        ''')
        drop = ['cleanup__Cleanup__Noisy__cleanup', 'print']
        self.assertEqual(uses['leaf'], {'output': ['leaf', *drop]})
        self.assertEqual(uses['spawns'], {'output': ['spawns', '__task_spawn_plain_leaf', 'leaf', *drop]})
        self.assertEqual(uses['chooses']['output'][0], 'chooses')
        self.assertEqual(uses['chooses']['output'][-2:], ['Show__i32__show', 'print'])
        self.assertEqual(uses['pure'], {})

    def test_function_values_count_where_they_are_named(self):
        uses = self.uses('''
            fn loud(x:i32)->i32 {print(x) return x}
            fn apply(f:fn(i32)->i32,x:i32)->i32 {return f(x)}
            fn names()->i32 {return apply(loud,2)}
            fn each(count:i32,step:ref fn(i32)->i32)->i32 {return step(count)}
            fn writes()->i32 {return each(3,fn [](x:i32)->i32 {print(x) return x})}
        ''')
        self.assertEqual(uses['apply'], {})
        self.assertEqual(uses['names'], {'output': ['names', 'loud', 'print']})
        self.assertEqual((uses['writes']['output'][0], uses['writes']['output'][-1]), ('writes', 'print'))

    def test_owned_closure_counts_where_it_is_written(self):
        uses = self.uses('''import "base:mem"

error Error { include mem.Error, include mem.ArenaError }

            fn make(space:mut Arena)->Error!own fn(i32)->i32 {
                return try closure_in(mut space,fn (x:i32)->i32 {print(x) return x})
            }
            fn use(f:own fn(i32)->i32)->i32 {return f(3)}
            fn main()->Error!void {
                mut heap = system_allocator()
                mut space=try arena(mut heap, 64)
                let made=use(try make(mut space))
                assert(made==3)
            }
        ''')
        # Lowering turns the call through f into calls of the literals it may hold.
        self.assertEqual(uses['use']['output'][-1], 'print')
        self.assertEqual((uses['make']['output'][0], uses['make']['output'][-1]), ('make', 'print'))
        self.assertEqual((uses['main']['output'][0], uses['main']['output'][-1]), ('main', 'print'))

    def test_clock_and_shortest_chain(self):
        uses = self.uses('''error Error { Failed }

            fn bounded(clock:time.Clock)->Error!void {
                try task_scope tasks=task.scope(task.sequential(),task.Policy.fail_fast) {
                    time.cancel_after(tasks, clock, time.from_nanos(1000))
                }
            }
            fn far() {near()}
            fn near() {print(1)}
            fn both() {far() near()}
            fn ring(n:i32) {if n>0 {ring(n-1)} near()}
        ''')
        self.assertEqual(uses['bounded']['clock'][-1], '__time_monotonic_ns')
        self.assertEqual(set(uses['bounded']), {'clock'})
        self.assertEqual(uses['both'], {'output': ['both', 'near', 'print']})
        self.assertEqual(uses['ring'], {'output': ['ring', 'near', 'print']})


if __name__ == '__main__':
    unittest.main()
