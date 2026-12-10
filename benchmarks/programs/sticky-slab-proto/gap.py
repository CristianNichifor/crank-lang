"""Per-function gap vs the C port for the sticky slab prototype (see patch.py).

    python3 gap.py MEASUREMENT_CHECKOUT OUT   # needs origin/chore/measurement's
    native_instruction_profile.py and tools/isample.c; OUT also holds c.bin
    (clang -std=c11 -O3 -g -Wall -Wextra main.c -lm) and in17 ("17\\n").
"""
import sys, json
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import native_instruction_profile as nip
D=Path(sys.argv[2]); data=(D/'in17').read_bytes()
rename=nip.crank_symbols(D/'base/module.ir.json'); rename['u_build_sticky']='build'; rename['uni_sticky_fail']='build'
out={}
def prof(p):
    n=nip.count(D/p, data, [])['instructions']
    shares,samples,note=nip.function_shares(D/p, data, n)
    return shares,samples,n,note
c=prof('c.bin')
out['c']={'instructions':c[2],'samples':c[1],'note':c[3],'symbols':{k:round(v,4) for k,v in sorted(c[0].items(),key=lambda kv:-kv[1])[:8]}}
for v in ('base.bin','s1.bin','s2.bin'):
    p=prof(v)
    rows=nip.gap_rows('binary-trees',(p[0],p[1],p[2]),(c[0],c[1],c[2]),rename)
    out[v]={'instructions':p[2],'samples':p[1],'note':p[3],'rows':rows,'symbols':{rename.get(k,k)+' ['+k+']':round(s,4) for k,s in sorted(p[0].items(),key=lambda kv:-kv[1])[:8]}}
json.dump(out,open(D/'gap.json','w'),indent=1)
for k,v in out.items():
    print(k, v['instructions'], v['note']); print('  symbols', v['symbols'])
    for r in v.get('rows',[]): print('  %-20s crank %13d  C %13d  ratio %s  se %.4f' % r)
