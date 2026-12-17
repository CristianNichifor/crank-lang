import sys,pathlib,unittest
sys.path[:0]=[str(pathlib.Path.cwd()),str(pathlib.Path.cwd()/'tests')]
import test_arena_domains as helpers
from frontend import compile_source,Ty
from ir import lower
from wasm_abi import signature
from backend import CBackend
from direct_wasm import DirectWasmBackend
class Edges(unittest.TestCase):
 compile=helpers.ArenaDomainTests.compile
 execute=helpers.ArenaDomainTests.execute
 compare=helpers.ArenaDomainTests.compare
 def test_pending_owner_precedes_later_try_push_failure(self):
  self.compare('''
    fn digit(trace:mut i32,n:i32){trace=trace*10+n}
    fn owner(trace:mut i32)->!Buffer(u8){digit(mut trace,1) return buffer_fill(1,7 as u8)}
    fn later(trace:mut i32)->!i32 {
      digit(mut trace,2) mut sink=try buffer_reserve(u8,0)
      try buffer_push(mut sink,8 as u8)
      return 0
    }
    fn consume(bytes:Buffer(u8),n:i32)->i32{return bytes[0] as i32+n}
    fn work(trace:mut i32)->!i32 {
      defer digit(mut trace,9)
      return consume(try owner(mut trace),try later(mut trace))
    }
    export fn probe()->i32 {
      mut trace=0 let n=work(mut trace) catch 79
      assert_equal(trace,129) assert_equal(live_allocations(),0)
      return n
    }
  ''',79)
 def test_stored_returned_equal_and_multiple_function_void_results(self):
  self.compare('''
    fn ok()->!void{return}
    fn bad()->!void{return fail("buffer full")}
    fn put(sink:mut Buffer(u8),byte:u8)->!void {return buffer_push(mut sink,byte)}
    fn tick(trace:mut i32)->!void {trace=trace*10+3 return}
    fn work()->!i32 {
      mut sink=try buffer_reserve(u8,1)
      let yes=put(mut sink,4 as u8) assert(yes==ok())
      let no=put(mut sink,5 as u8) assert(no==bad())
      assert(put(mut sink,6 as u8)==bad())
      mut trace=0 try tick(mut trace) try tick(mut trace)
      assert_equal(trace,33) assert_equal(sink[0],4 as u8)
      return 83
    }
    export fn probe()->i32{let n=work() catch -1 assert_equal(live_allocations(),0) return n}
  ''',83)
if __name__=='__main__':unittest.main()
