import sys,json,hashlib
from pathlib import Path
sys.path.insert(0,str(Path.cwd()))
import wasm_binary as wasm
import profile_error_results as profile
from conformance import checked
from direct_wasm import DirectWasmBackend
from benchmark_config_arena import workloads
out=Path('/tmp/arena-try-push-candidate');out.mkdir(exist_ok=True)
recorded={}
class Recording(wasm.Module):
 def define_function(self,i,locals_,code):
  recorded[i]=(tuple(locals_),code);super().define_function(i,locals_,code)
b=DirectWasmBackend(checked(Path('examples/config-arena-report.uni')));b.module=Recording();original,_=b.generate();(out/'original.wasm').write_bytes(original)
old=profile.names_for
def names_for(backend):
 names=old(backend)
 for i in range(len(backend.module._functions)):names.setdefault(i,'runtime:'+str(i))
 return names
profile.names_for=names_for
sites=profile.inspect_module(b,out,recorded,wasm)
wire,expected=workloads()['medium'];(out/'input.bin').write_bytes(wire);(out/'expected.json').write_text(json.dumps({'status':expected[0],'stdout':expected[1].decode()}))
(out/'metadata.json').write_text(json.dumps({'commit':'638735c','fixture':'examples/config-arena-report.uni','input_bytes':len(wire),'input_sha256':hashlib.sha256(wire).hexdigest(),'original_sha256':hashlib.sha256(original).hexdigest(),'sites':sites},indent=2))
print('instrumented sites',len(sites),'bytes',len(wire))
