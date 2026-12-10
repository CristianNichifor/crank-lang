"""Hand-edit of the emitted C for main_pair.uni: what 'try slab.reserve(nodes, 2)' would prove.

    python3 uni.py build benchmarks/programs/reserve-proof-proto/main_pair.uni --release \
        --target native --native-artifact exe -o OUT/pairchk     # or --target wasm
    python3 patch_pair.py OUT/pairchk     # writes OUT/pairchk/{rebuilt,proven,proven_short}.c
proven: fill's first push compares 'capacity - len < 2' (the reserve), its
second push has no compare. Everything else is the compiler's output.
"""
import re, sys
W=sys.argv[1]+'/'
c=open(W+'module.c').read()
sites=list(re.finditer(r'if \((u_buffer_\d+)->len == \1->capacity\) \{', c))
assert len(sites)==3, len(sites)
first, second = sites[0], sites[1]
p=c[:first.start()]+'if (%s->capacity - %s->len < 2) {'%(first.group(1),first.group(1))+c[first.end():second.start()]+'if (0) {'+c[second.end():]
t=re.search(r'(u_v_\d+)\.value\.capacity = (u_v_\d+); \}', p)
short=p[:t.start()]+'%s.value.capacity = %s - 1; }'%t.groups()+p[t.end():]
open(W+'rebuilt.c','w').write(c); open(W+'proven.c','w').write(p); open(W+'proven_short.c','w').write(short)
