"""Nominal copyable-key policies and their generic chained map."""
import subprocess
import tempfile
import unittest
from pathlib import Path
from tools.checks.conformance import checked
from crank_lang.frontend.frontend import Fault, Node
from crank_lang.interpreter.runtime import Interpreter, Result
from crank_lang.backends.c.backend import build
from crank_lang.backends.c.native_build import host_target
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
import test_direct_wasm as scalar

POLICY = '''import "base:mem"
import "core:key_map"
pub error Error { include key_map.Error, include mem.Error, include mem.ArenaError }
fn hash_key(k:i32)->u64 { return (k as u64) % 4 }
fn equal_key(a:i32,b:i32)->bool { return a == b }
keypolicy IntKey(i32) { hash: hash_key, equal: equal_key }
'''

class KeyPolicies(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder=Path(temp.name).resolve()

    def source(self, text):
        path=self.folder/'main.crk'; path.write_text(text)
        return checked(path)

    def reject(self,text,code):
        with self.assertRaises(Fault) as caught: self.source(text)
        self.assertEqual(caught.exception.diagnostic.code,code)

    def test_nominal_dispatch_eager_operands_and_ir_erasure(self):
        ir=self.source(POLICY+'''fn next(n:mut i32)->i32 { n+=1 return n }
export extern "C" fn probe()->i32 { mut n:i32=0
 let same=key_equal(IntKey,next(mut n),next(mut n))
 assert(!same)
 key_policy_check(IntKey,i32)
 return n
}
fn main() { print(probe()) }
''')
        lines=[]; Interpreter(ir,lines.append).run('main');self.assertEqual(lines,['2'])
        calls=[]
        def visit(value):
            if isinstance(value,Node):
                self.assertNotIn('key_policy_operation',value.attrs)
                if value.kind=='call': calls.append(value.attrs.get('callee',value.children[0].value))
                visit(value.children);visit(value.attrs)
            elif isinstance(value,dict):
                for item in value.values():visit(item)
            elif isinstance(value,list):
                for item in value:visit(item)
        visit(list(ir.functions.values()))
        self.assertFalse(set(calls)&{'key_hash','key_equal','key_policy_check'})
        self.assertIn('equal_key',calls)
        self.assertEqual(calls.count('assert'),1)
        for engine in ('native','clang','direct'):
            out=self.folder/engine
            if engine=='direct':build_direct(ir,out)
            else:build(ir,out,target='native' if engine=='native' else 'wasm',optimize=True)
            if engine=='native':
                run=subprocess.run([out / host_target().program_name],capture_output=True,check=True)
                self.assertEqual(run.stdout,b'2\n')
            else:self.assertEqual(scalar.DirectWasmTests.execute(self,out,[('probe',[])]),[{'value':'2'}])

    def test_copyable_keys_owning_values_collision_growth_and_take(self):
        ir=self.source(POLICY+'''
export extern "C" fn probe()->i32 {
 mut heap = system_allocator()
 mut table=try key_map.new(i32,Buffer(u8),IntKey,mut heap,1)
 mut i:i32=0
 while i<24 { let b=try buffer(u8,mut heap,1) try key_map.add(i32,Buffer(u8),IntKey,mut table,i,move b) i+=1 }
 let old=try key_map.update(i32,Buffer(u8),IntKey,mut table,7,try buffer(u8,mut heap,2))
 assert(old.len==1)
 let result=try key_map.take(i32,Buffer(u8),IntKey,mut table,7)
 assert(result.len==2)
 assert(key_map.remove(i32,Buffer(u8),IntKey,mut table,9))
 let count=key_map.len(i32,Buffer(u8),IntKey,table)
 assert(live_allocations()==0)
 return count as i32
}
fn main() { print(probe()) }
'''.replace('export extern "C" fn probe()->i32','fn run()->Error!i32').replace('fn main() { print(probe()) }','export extern "C" fn probe()->i32 { return run() catch -1 }\nfn main() { print(probe()) }'))
        lines=[];Interpreter(ir,lines.append,limit=2000000).run('main');self.assertEqual(lines,['22'])
        for engine in ('native','clang','direct'):
            out=self.folder/engine
            if engine=='direct':build_direct(ir,out)
            else:build(ir,out,target='native' if engine=='native' else 'wasm',optimize=True)
            if engine=='native':self.assertEqual(subprocess.check_output([out / host_target().program_name]),b'22\n')
            else:self.assertEqual(scalar.DirectWasmTests.execute(self,out,[('probe',[]),('probe',[])]),[{'value':'22'},{'value':'22'}])

    def test_effects_and_signatures_rejected(self):
        for body in ['print(k) return 1','return live_allocations() as u64','mut heap=system_allocator() let b=try buffer(u8,mut heap,1) return b.len as u64']:
            text=POLICY.replace('return (k as u64) % 4',body)+'fn main() {}'
            with self.assertRaises(Fault):self.source(text)
        self.reject(POLICY.replace('equal_key(a:i32,b:i32)','equal_key(a:i32,b:u32)')+'fn main() {}','E184')
        self.reject(POLICY+'fn main() { key_policy_check(IntKey,u32) }','E184')
        self.reject('type NotPolicy {} fn main(){ key_hash(NotPolicy,1) }','E184')

    def test_effects_follow_helpers_and_defer(self):
        for helper in ['print(k)','defer print(k)']:
            self.reject(POLICY.replace('return (k as u64) % 4','return h(k)')+f'fn h(k:i32)->u64 {{ {helper} return 1 }} fn main() {{}}','E185')

    def test_effects_follow_drop_bodies(self):
        source = ('import "base:cleanup"\n' + POLICY.replace('return (k as u64) % 4', 'let g=Guard {id:k} return g.id as u64')
                  + 'type Guard {id:i32} impl cleanup.Cleanup for Guard {fn cleanup(self:mut Self) {BODY}} fn main() {}')
        self.reject(source.replace('BODY', 'print(self.id)'), 'E185')
        self.source(source.replace('BODY', 'self.id=0'))

    def test_policy_identity_is_part_of_map_type(self):
        self.reject(POLICY+'''
keypolicy Another(i32) { hash:hash_key,equal:equal_key }
fn main()->Error!void { mut heap = system_allocator() mut m=try key_map.new(i32,i32,IntKey,mut heap,1) key_map.contains(i32,i32,Another,mut m,1) }
''','E103')

    def test_composite_specialized_key_and_distinct_nominal_types(self):
        ir=self.source("""import "core:key_map"
error Error { include key_map.Error }
type Box(comptime T:Type) { value:T }
fn bh(k:Box(u8))->u64 { return k.value as u64 }
fn be(a:Box(u8),b:Box(u8))->bool { return a.value==b.value }
keypolicy Bytes(Box(u8)){ hash:bh,equal:be }
fn main()->Error!void {
 mut heap = system_allocator()
 mut table=try key_map.new(Box(u8),i32,Bytes,mut heap,1)
 try key_map.add(Box(u8),i32,Bytes,mut table,Box(u8){value:7},42)
 print(try key_map.get(Box(u8),i32,Bytes,table,Box(u8){value:7}))
 return
}
""")
        lines=[];Interpreter(ir,lines.append).run('main');self.assertEqual(lines,['42'])
        self.reject("""type A { x:i32 } type B { x:i32 }
fn h(k:A)->u64{return 1} fn equal(a:A,b:A)->bool{return a.x==b.x}
keypolicy AP(A){hash:h,equal:equal}
fn main(){key_policy_check(AP,B)}""",'E184')

    def test_refused_bucket_push_leaves_the_map_unchanged(self):
        ir=self.source(POLICY+"""
fn added(m:mut key_map.Map(i32,i32,IntKey), key:i32)->bool {
 key_map.add(i32,i32,IntKey,mut m,key,key*10) catch { return false }
 return true
}
fn work()->Error!i32 {
 mut heap = system_allocator()
 mut m=try key_map.new(i32,i32,IntKey,mut heap,8)
 mut i:i32=0
 while i<6 {
  let before=key_map.len(i32,i32,IntKey,m)
  if !added(mut m,i) {
   assert_equal(key_map.len(i32,i32,IntKey,m),before)
   assert(!key_map.contains(i32,i32,IntKey,mut m,i))
   try key_map.add(i32,i32,IntKey,mut m,i,i*10)
  }
  assert_equal(key_map.len(i32,i32,IntKey,m),before+1)
  i+=1
 }
 i=0
 while i<6 { assert_equal(try key_map.get(i32,i32,IntKey,m,i),i*10) i+=1 }
 return key_map.len(i32,i32,IntKey,m) as i32
}
export extern "C" fn probe()->i32 {let n=work() catch -1 assert(live_allocations()==0) return n}
fn main(){}""")
        # new pushes its eight buckets first; six keys in eight buckets never rehash,
        # so every later push is the one that add ends in.
        for turn in range(9, 15):
            vm=Interpreter(ir); real_call=vm.call; seen=0
            def refuse(node):
                nonlocal seen
                if vm.checker.call_parts(node)[0]=='buffer.push':
                    seen+=1
                    if seen==turn: return Result(error='allocation failed')
                return real_call(node)
            vm.call=refuse
            with self.subTest(turn=turn):
                self.assertEqual(vm.run('probe'),6)
                self.assertEqual(seen,15)
                self.assertEqual(vm.live,0)

    def test_set_arena_and_failed_growth_preserve_contents(self):
        ir=self.source('import "core:key_set"\n'+POLICY+"""
fn work()->Error!i32 {
 mut heap = system_allocator()
 mut arena_owner=try arena(mut heap, 512)
 mut values=try key_set.create(i32,IntKey,mut arena_owner,1)
 mut inserted:i32=0
 while inserted<100 {
  let good=key_set.insert(i32,IntKey,mut values,inserted) catch false
  if !good { break }
  inserted+=1
 }
 assert(inserted>0 and inserted<100)
 mut j:i32=0 while j<inserted {assert(key_set.has(i32,IntKey,mut values,j)) j+=1}
 assert(!(try key_set.insert(i32,IntKey,mut values,0)))
 assert(key_set.size(i32,IntKey,values)==inserted as usize)
 assert(key_set.remove(i32,IntKey,mut values,0))
 return 42
}
export extern "C" fn probe()->i32 {let n=work() catch -1 assert(live_allocations()==0) return n}
fn main(){print(probe())}
""")
        lines=[];Interpreter(ir,lines.append).run('main');self.assertEqual(lines,['42'])
        for engine in ('clang','direct'):
            out=self.folder/engine
            if engine=='direct':build_direct(ir,out,wasm_memory_pages=2)
            else:build(ir,out,target='wasm',optimize=True,wasm_memory_pages=2)
            self.assertEqual(scalar.DirectWasmTests.execute(self,out,[('probe',[]),('probe',[])]),[{'value':'42'},{'value':'42'}])

    def test_missing_and_owning_key_policy_diagnostics_have_source_spans(self):
        cases=[
            ('type Missing {} fn main(){key_hash(Missing,1)}','E184'),
            ('import "core:key_map"\nerror Error { include key_map.Error }\ntype Missing {}\nfn main()->Error!void { mut heap = system_allocator() let m=try key_map.new(i32,i32,Missing,mut heap,0) return}','E184'),
            ("""type Owned {bytes:Buffer(u8)}
fn h(k:Owned)->u64{return 1}
fn same(a:Owned,b:Owned)->bool{return true}
keypolicy Bad(Owned){hash:h,equal:same}
fn main(){}""",'E184'),
            ("""fn h(k:Buffer(u8))->u64{return 1}
fn same(a:Buffer(u8),b:Buffer(u8))->bool{return true}
keypolicy Bad(Buffer(u8)){hash:h,equal:same}
fn main(){}""",'E184')]
        for source,code in cases:
            with self.subTest(source=source):
                with self.assertRaises(Fault) as caught:self.source(source)
                diagnostic=caught.exception.diagnostic
                self.assertEqual(diagnostic.code,code)
                self.assertGreater(diagnostic.token.line,0)
                self.assertGreater(diagnostic.token.col,0)
                self.assertEqual(Path(diagnostic.token.file),self.folder/'main.crk')
                self.assertTrue(diagnostic.token.text)

    def test_module_private_functions_controlled_policy_export(self):
        # Export only the policy; helper names remain module-private.
        (self.folder/'policy.crk').write_text('module policy\n'+POLICY.replace('keypolicy IntKey','pub keypolicy IntKey'))
        ir=self.source('import policy.{IntKey}\nfn main(){ print(key_hash(IntKey,9)) }')
        lines=[];Interpreter(ir,lines.append).run('main');self.assertEqual(lines,['1'])
        self.reject('import policy.{hash_key}\nfn main(){}','E204')

if __name__=='__main__':unittest.main()
