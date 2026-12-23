"""Standalone conservative transitive function effect analysis."""
from pathlib import Path
import tempfile
import unittest

from tools.checks.conformance import checked
from crank_lang.frontend.frontend import Node, Ty
from crank_lang.semantics.function_effects import compute_function_effects


class FunctionEffectsTests(unittest.TestCase):
    def program(self, source):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'program.crk'
            path.write_text(source)
            return checked(path)

    def effects(self, source):
        return compute_function_effects(self.program(source))

    def test_scalar_and_recursive_transitive_summaries(self):
        summaries = self.effects('''
            fn scalar(x:i32)->i32 {return x}
            fn pure_rec(n:i32)->i32 {if n>0 {return pure_rec(n-1)} return 0}
            fn observe()->u64 {return identity_token()}
            fn relay()->u64 {return observe()}
        ''')
        self.assertFalse(summaries['scalar']['may_unknown'])
        self.assertFalse(summaries['scalar']['may_mutable_state'])
        self.assertFalse(summaries['pure_rec']['may_mutable_state'])
        self.assertTrue(summaries['pure_rec']['may_diverge'])
        self.assertTrue(summaries['observe']['may_mutable_state'])
        self.assertTrue(summaries['observe']['may_trap'])
        self.assertTrue(summaries['relay']['may_mutable_state'])

    def test_io_allocator_cleanup_and_mutation(self):
        summaries = self.effects('''
            import "base:mem"
            error Error { include mem.Error }
            fn output()->void {print(1)}
            fn allocate()->Error!Buffer(u8) { mut heap = system_allocator() return try buffer(u8,mut heap,1)}
            fn release(b:Buffer(u8)) {}
            fn mutate(x:mut i32) {x=2}
            fn read_allocations()->usize {return live_allocations()}
        ''')
        self.assertTrue(summaries['output']['may_io'])
        self.assertTrue(summaries['allocate']['may_allocate'])
        self.assertTrue(summaries['release']['may_release'])
        self.assertTrue(summaries['mutate']['may_mutable_state'])
        self.assertTrue(summaries['read_allocations']['may_mutable_state'])

    def test_drop_bodies_are_call_edges(self):
        summaries = self.effects('''
            import "base:mem"
            error Error { include task.Error, include mem.ArenaError, include mem.Error }
            import "base:cleanup"
            type Noisy {id:i32}
            impl cleanup.Cleanup for Noisy {fn cleanup(self:mut Self) {report(self.id)}}
            fn report(id:i32) {print(id)}
            type Quiet {id:i32}
            impl cleanup.Cleanup for Quiet {fn cleanup(self:mut Self) {self.id=0}}
            type Box(comptime T:Type) {value:T}
            enum Slot {
                Empty
                Full(Box(Noisy))
            }
            fn local()->i32 {let n=Noisy {id:1} return n.id}
            fn nested()->i32 {let b=Box(Noisy) {value:Noisy {id:1}} return b.value.id}
            fn owned(s:Slot) {}
            fn generic(comptime T:Type,b:Box(T)) {}
            fn loud() {generic(Noisy,Box(Noisy) {value:Noisy {id:1}})}
            fn soft() {generic(Quiet,Box(Quiet) {value:Quiet {id:1}})}
            fn carved()->Error!void {
                mut heap = system_allocator()
                mut space=try arena(mut heap, 256)
                mut list=try buffer.reserve(Noisy,mut space,1)
                try buffer.push(mut list,Noisy {id:1})
            }
            fn replaces(b:mut Box(Noisy)) {b.value=Noisy {id:2}}
            fn clears(s:mut Slab(Noisy)) {slab_clear(mut s)}
            fn spawns()->Error!void {
                try task_scope tasks=task.scope(task.sequential(),task.Policy.join_all) {
                    let a=try spawn tasks, local()
                }
            }
            fn caller()->i32 {return nested()}
            fn reads(n:ref Noisy)->i32 {return n.id}
            fn lends(n:mut Noisy) {n.id=2}
        ''')
        for name in ('local', 'nested', 'owned', 'loud', 'carved', 'replaces', 'clears', 'spawns', 'caller'):
            self.assertTrue(summaries[name]['may_io'], name)
        for name in ('soft', 'reads', 'lends'):
            self.assertFalse(summaries[name]['may_io'], name)
        self.assertIn('callee:cleanup__Cleanup__Noisy__cleanup', summaries['nested']['reasons'])
        origin = summaries['caller']['origins']['may_io']
        self.assertEqual(origin['call_chain'],
                         ['caller', 'nested', 'cleanup__Cleanup__Noisy__cleanup', 'report'])
        self.assertEqual((origin['operation'], origin['line']), ('io:print', 7))

    def test_every_system_allocation_is_known(self):
        summaries = self.effects('''
            import "base:mem"
            error Error { include mem.Error }
            fn reserves()->Error!Buffer(u8) { mut heap = system_allocator() return try buffer.reserve(u8,mut heap,1)}
            fn fills()->Error!Buffer(u8) { mut heap = system_allocator() return try buffer.fill(mut heap,2,7 as u8)}
            fn copies(x:[]u8)->Error!Buffer(u8) { mut heap = system_allocator() return try clone(mut heap, x)}
        ''')
        for name in ('reserves', 'fills', 'copies'):
            self.assertTrue(summaries[name]['may_allocate'], name)
            for flag in ('may_unknown', 'may_io', 'may_foreign'): self.assertFalse(summaries[name][flag], (name, flag))

    def test_clock_read_is_a_known_state_observation(self):
        summaries = self.effects('''
            error Error { Failed }
            fn bounded(clock:time.Clock)->Error!void {
                try task_scope tasks=task.scope(task.sequential(),task.Policy.fail_fast) {
                    time.cancel_after(tasks, clock, time.from_nanos(1000))
                }
            }
        ''')
        bounded = summaries['bounded']
        self.assertTrue(bounded['may_mutable_state'])
        for flag in ('may_unknown', 'may_foreign', 'may_io', 'may_allocate'): self.assertFalse(bounded[flag], flag)

    def test_foreign_and_unknown_fail_closed(self):
        ir = self.program('fn helper()->i32 {return 1}')
        function = ir.functions['helper']
        call = Node('call', function.token, children=[Node('name', function.token, 'future_builtin')], attrs={'resolved': Ty('i32')})
        function.children.insert(0, call)
        summary = compute_function_effects(ir)['helper']
        self.assertTrue(summary['may_unknown'])
        for flag in ('may_mutable_state', 'may_io', 'may_allocate', 'may_release',
                     'may_allocator_mutation', 'may_foreign', 'may_trap', 'may_diverge'):
            self.assertTrue(summary[flag], flag)
        self.assertTrue(summary['may_mutable_state'])
        self.assertTrue(summary['may_io'])
        self.assertTrue(summary['may_allocate'])
        ir.foreign_functions['foreign_fn'] = Node('fn', function.token, attrs={'params': [], 'return': Ty('i32')})
        call.children[0].value = 'foreign_fn'
        summary = compute_function_effects(ir)['helper']
        self.assertTrue(summary['may_foreign'])
        self.assertTrue(summary['may_release'])

    def test_unknown_node_is_conservative(self):
        ir = self.program('fn helper()->i32 {return 1}')
        function = ir.functions['helper']
        function.children.insert(0, Node('future_statement', function.token))
        summary = compute_function_effects(ir)['helper']
        self.assertTrue(summary['may_unknown'])
        for flag in ('may_mutable_state', 'may_io', 'may_allocate', 'may_release',
                     'may_allocator_mutation', 'may_foreign', 'may_trap', 'may_diverge'):
            self.assertTrue(summary[flag], flag)

    def test_allocator_operations_and_traps_are_conservative(self):
        summaries = self.effects('''
            import "base:mem"
            error Error { include mem.Error }
            fn grow(b:mut Buffer(u8))->Error!void {try buffer.grow(mut b, 2) return}
            fn inspect(b:Buffer(u8), i:usize)->u8 {return b[i]}
            fn arithmetic(x:i32, y:i32)->i32 {return (x+y)*y}
        ''')
        self.assertTrue(summaries['grow']['may_allocate'])
        self.assertTrue(summaries['grow']['may_release'])
        self.assertTrue(summaries['inspect']['may_trap'])
        self.assertTrue(summaries['arithmetic']['may_trap'])

    def test_native_provider_cleanup_may_call_foreign_callback(self):
        ir = self.program('fn consume(b:Buffer(u8)) {}')
        ir.native_providers = {'fixture': object()}
        summary = compute_function_effects(ir)['consume']
        self.assertTrue(summary['may_release'])
        self.assertTrue(summary['may_foreign'])
        self.assertTrue(summary['may_unknown'])
        for flag in ('may_mutable_state', 'may_io', 'may_allocate', 'may_release',
                     'may_allocator_mutation', 'may_trap', 'may_diverge'):
            self.assertTrue(summary[flag], flag)

    def test_unknown_node_value_fails_closed(self):
        ir = self.program('fn helper()->i32 {return 1}')
        ir.functions['helper'].children.insert(0, None)
        summary = compute_function_effects(ir)['helper']
        self.assertTrue(summary['may_unknown'])
        for flag in ('may_mutable_state', 'may_io', 'may_allocate', 'may_release',
                     'may_allocator_mutation', 'may_foreign', 'may_trap', 'may_diverge'):
            self.assertTrue(summary[flag], flag)

    def test_long_helper_chain_and_mutual_recursion(self):
        token = self.program('fn seed()->i32 {return 1}').functions['seed'].token
        functions = {}
        count = 2000
        for index in range(count):
            name = 'f' + str(index)
            target = ('f' + str(index + 1)) if index + 1 < count else 'effect'
            fn = Node('fn', token, name, children=[Node('call', token, children=[Node('name', token, target)])], attrs={'params': []})
            functions[name] = fn
        functions['effect'] = Node('fn', token, 'effect', children=[Node('call', token, children=[Node('name', token, 'identity_token')])], attrs={'params': []})
        functions['left'] = Node('fn', token, 'left', children=[Node('call', token, children=[Node('name', token, 'right')])], attrs={'params': []})
        functions['right'] = Node('fn', token, 'right', children=[Node('call', token, children=[Node('name', token, 'left')])], attrs={'params': []})
        class FakeIR:
            records = {}
            foreign_functions = {}
            native_providers = {}
            def __init__(self): self.functions = functions
            def call_parts(self, node): return node.children[0].value, node.children[1:]
        summaries = compute_function_effects(FakeIR())
        self.assertTrue(summaries['f0']['may_mutable_state'])
        self.assertTrue(summaries['left']['may_diverge'])
        self.assertTrue(summaries['right']['may_diverge'])

    def test_summary_is_insertion_order_independent_and_does_not_mutate_ir(self):
        source = '''
            fn leaf()->u64 {return identity_token()}
            fn relay()->u64 {return leaf()}
            fn scalar()->i32 {return 1}
        '''
        ir = self.program(source)
        before = ir.dump()
        first = compute_function_effects(ir)
        self.assertEqual(ir.dump(), before)
        ir.functions = dict(reversed(tuple(ir.functions.items())))
        second = compute_function_effects(ir)
        self.assertEqual(first, second)

    def chain_ir(self, depth):
        token = type('Token', (), {'line': 1, 'col': 1, 'file': 'test'})()
        def fn(name, callee):
            call = Node('call', token, children=[Node('name', token, callee)])
            return Node('fn', token, name, children=[call], attrs={'params': []})
        functions = {'leaf': fn('leaf', 'identity_token'), 'f0': fn('f0', 'leaf'), 'idle': Node('fn', token, 'idle', attrs={'params': []})}
        functions.update((f'f{i}', fn(f'f{i}', f'f{i - 1}')) for i in range(1, depth))
        functions['ping'], functions['pong'] = fn('ping', 'pong'), fn('pong', 'ping')
        class FakeIR:
            records = {}
            foreign_functions = {}
            native_providers = {}
            def call_parts(self, node): return node.children[0].value, node.children[1:]
        ir = FakeIR()
        ir.functions = functions
        return ir

    def test_call_chains_are_exact_and_independent_for_every_caller(self):
        depth = 40
        summaries = compute_function_effects(self.chain_ir(depth))
        expected = [f'f{i}' for i in reversed(range(depth))] + ['leaf']
        chains = []
        for start, name in enumerate(expected):
            summary = summaries[name]
            self.assertEqual(set(summary['origins']), {'may_mutable_state', 'may_trap'})
            for flag, origin in summary['origins'].items():
                self.assertEqual(origin['call_chain'], expected[start:])
                self.assertEqual(origin['operation'], {'may_mutable_state': 'state-observation:identity_token',
                                                       'may_trap': 'intrinsic-may-trap:identity_token'}[flag])
                chains.append(origin['call_chain'])
            self.assertEqual(summary['reasons'], ['callee:' + expected[start + 1]] if name != 'leaf' else
                             ['intrinsic-may-trap:identity_token', 'state-observation:identity_token'])
        # A report owns each chain: changing one leaves every other summary as it was.
        self.assertEqual(len({id(chain) for chain in chains}), len(chains))
        chains[0].clear()
        self.assertEqual(summaries[expected[1]]['origins']['may_trap']['call_chain'], expected[1:])
        self.assertEqual({key for key, value in summaries['idle'].items() if value}, {'version'})
        self.assertEqual(list(summaries['idle'])[-2:], ['reasons', 'origins'])
        self.assertEqual(summaries['ping']['origins']['may_diverge']['call_chain'], ['ping'])
        self.assertEqual(summaries['pong']['origins']['may_diverge']['call_chain'], ['pong', 'ping'])
        self.assertEqual(summaries['pong']['reasons'], ['callee:ping', 'recursive-call-cycle'])

    def test_roots_and_origin_switches_keep_the_flags_and_chains_of_the_full_report(self):
        ir = self.chain_ir(12)
        full = compute_function_effects(ir)
        rooted = compute_function_effects(ir, roots={'f7', 'pong', 'idle'})
        bare = compute_function_effects(ir, origins=False)
        for name, summary in full.items():
            flags = {key: value for key, value in summary.items() if key != 'origins'}
            self.assertEqual(bare[name], flags)
            self.assertEqual(rooted[name], {**flags, 'origins': summary['origins'] if name in {'f7', 'pong', 'idle'} else {}})

    def test_shared_and_unknown_nodes_are_reported_at_their_first_use(self):
        first = type('Token', (), {'line': 3, 'col': 5, 'file': 'test'})()
        later = type('Token', (), {'line': 9, 'col': 2, 'file': 'test'})()
        shared = Node('index', first, children=[Node('name', first, 'items'), Node('literal', first, 0)])
        loop = Node('while', later, children=[Node('literal', later, True)],
                    attrs={'body': [Node('expr_stmt', later, children=[shared])], 'else': [Node('mystery', later)]})
        ir = self.chain_ir(1)
        ir.functions = {'walk': Node('fn', first, 'walk', children=[Node('expr_stmt', first, children=[shared]), loop, 7],
                                     attrs={'params': []})}
        summary = compute_function_effects(ir)['walk']
        self.assertEqual(summary['reasons'], ['loop-may-diverge', 'operation-may-trap:index', 'unknown-node-value', 'unknown-node:mystery'])
        self.assertEqual(summary['origins']['may_trap'], {'operation': 'operation-may-trap:index', 'call_chain': ['walk'],
                                                          'file': 'test', 'line': 3, 'column': 5})
        self.assertEqual(summary['origins']['may_diverge']['line'], 9)
        self.assertEqual(summary['origins']['may_unknown'], {'operation': 'unknown-node:mystery', 'call_chain': ['walk'],
                                                             'file': 'test', 'line': 9, 'column': 2})


if __name__ == '__main__':
    unittest.main()
