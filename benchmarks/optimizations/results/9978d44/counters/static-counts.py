import sys,inspect,json,hashlib
from pathlib import Path
from collections import Counter
sys.path.insert(0,str(Path.cwd()))
from conformance import checked
from direct_wasm import DirectWasmBackend
import resource_profile as rp
source=inspect.getsource(rp._instructions).replace('def _instructions(body):','def count_instructions(body,counts):').replace('        opcode = body.byte()','        opcode = body.byte()\n        counts[opcode] += 1').replace('            raise ValueError("Wasm contains memory.grow")','            body.leb()').replace('            extension = body.leb()','            extension = body.leb()\n            counts[(opcode,extension)] += 1')
ns=dict(rp.__dict__);exec(source,ns)
import direct_wasm_memory as dm
if len(sys.argv)>2:
 import subprocess,types
 old=subprocess.check_output(['git','show','638735c:direct_wasm_memory.py'],text=True)
 dm=types.ModuleType('direct_wasm_memory');dm.__file__='baseline_direct_wasm_memory.py'
 exec(compile(old,dm.__file__,'exec'),dm.__dict__);sys.modules['direct_wasm_memory']=dm
frames={};generate=dm.MemoryEmitter.generate
def tracked_generate(self):
 code=generate(self);frames[self.fn.value]=self.frame_size;return code
dm.MemoryEmitter.generate=tracked_generate
ir=checked(Path('examples/config-arena-report.uni'));emitter=DirectWasmBackend(ir);binary,_=emitter.generate();rows={}
for name,index in emitter.functions.items():
 counts=Counter();ns['count_instructions'](rp._Reader(emitter.module._bodies[index]),counts)
 rows[name]={'loads':sum(counts[x] for x in range(0x28,0x36)),'stores':sum(counts[x] for x in range(0x36,0x3f)),'i32_load':counts[0x28],'i64_load':counts[0x29],'load8':counts[0x2d],'calls':counts[0x10],'memory_copy':counts[(0xfc,10)],'bytes':len(emitter.module._bodies[index]),'frame_bytes':frames.get(name)}
out={'source':'examples/config-arena-report.uni','binary_bytes':len(binary),'binary_sha256':hashlib.sha256(binary).hexdigest(),'functions':rows}
Path(sys.argv[1]).write_text(json.dumps(out,indent=2)+'\n')
for name,row in rows.items():
 if any(name.endswith('.'+p) for p in ['skip_space','name_end','copy_name','decode_value','scan_assignment','scan_line','parse']):print(name,row)
print('binary_bytes',len(binary))
