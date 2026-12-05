import sys,json
from pathlib import Path
sys.path.insert(0,str(Path.cwd()))
from conformance import checked
from direct_wasm import DirectWasmBackend
from direct_wasm_memory import MemoryEmitter
from frontend import expression_children
from unittest.mock import patch
from wasm_binary import global_get,global_set,const,OP
import wasm_binary as wasm
import profile_error_results as profile
from benchmark_config_arena import workloads
out=Path('/tmp/arena-try-push-sites');out.mkdir(exist_ok=True)
recorded={};candidate={};old_emit=MemoryEmitter.emit_expr
class Recording(wasm.Module):
 def define_function(self,i,locals_,code):recorded[i]=(tuple(locals_),code);super().define_function(i,locals_,code)
def emit(self,node):
 code=old_emit(self,node)
 if node.kind=='prefix' and node.value=='try' and node.attrs['resolved'].name=='void' and node.children[0].kind=='call' and self.backend.ir.call_parts(node.children[0])[0]=='buffer_push':
  name=self.fn.value
  if name not in candidate:candidate[name]=self.backend.module.declare_global('i64',0,export='profile.trypush.'+name)
  index=candidate[name]
  return global_get(index)+const(1,'i64')+OP['i64.add']+global_set(index)+code
 return code
b=DirectWasmBackend(checked(Path('examples/config-arena-report.uni')));b.module=Recording()
with patch.object(MemoryEmitter,'emit_expr',emit):original,_=b.generate()
(out/'original.wasm').write_bytes(original)
old=profile.names_for
def names_for(backend):
 names=old(backend)
 for i in range(len(backend.module._functions)):names.setdefault(i,'runtime:'+str(i))
 return names
profile.names_for=names_for;profile.inspect_module(b,out,recorded,wasm)
wire,expected=workloads()['medium'];(out/'input.bin').write_bytes(wire);(out/'expected.json').write_text(json.dumps({'status':expected[0],'stdout':expected[1].decode()}))
(out/'candidate-sites.json').write_text(json.dumps(candidate));print(candidate)
