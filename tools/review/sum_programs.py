"""Random programs for the overflow checks that compiled code leaves out.

Each function is a loop of the form v = v * 10 + d under a limit on d and a
bound on the number of rounds, for seven integer types, with writes to d, to
the counter and to the slice placed before and after the sum. The interpreter
checks every operation; a backend that gives another result removed a check it
needed. These programs report finding 8 of docs/status/safety-review.md on f31bb101.

    python3 tools/review/sum_programs.py --seeds 0:20 --backends native,direct-wasm

A seed always gives the same program. Exit code 1 means a difference was found.
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.review import harness

LIM={'u8':(0,255),'u16':(0,65535),'u32':(0,2**32-1),'i32':(-2**31,2**31-1),'i16':(-2**15,2**15-1),'u64':(0,2**64-1),'i64':(-2**63,2**63-1)}
HEAD='fn dig(b: u32) -> bool { return b >= 0 and b <= 9 }\nfn bump(i: mut usize) { i = 0 }\n'
def func(r,k):
    T=r.choice(['u32','u32','i32','i32','u8','i16','u16','i64','u64']); lo,hi=LIM[T]; mx=r.choice([0,1,5,7,9,9,9,57,100])
    K=r.choice([1,2,3,4,5,8,9,9,10,18,19,20,40]); base=r.random()<.4
    g=r.choice(['==','==','>=','>']); meas='i - st' if base else 'i'
    sgn=lo<0; lows=r.choice(['0','0','-9','-1']) if sgn else '0'
    D=r.choice(['d','d','s[k]','s[i]'])
    lim='%s <= %d'%(D,mx) if r.random()<.8 else '%d >= %s'%(mx,D)
    if sgn and r.random()<.85 or r.random()<.2: lim='%s >= %s and %s'%(D,lows,lim)
    if T=='u32' and r.random()<.2: lim='dig(%s)'%D
    if r.random()<.15: lim='(%s) and d != n'%lim
    mul=r.choice([1,2,3,10,10,10,10,16,255])
    e=r.choice(['v * %d + %s'%(mul,D)]*4+['v * %d - %s'%(mul,D),'%s + v * %d'%(D,mul),'v * %d + (%s - %d)'%(mul,D,r.choice([0,1,48])),'v + %s * %s'%(D,D),'(v + %s) * %d'%(D,mul),'v * v + 1','v * %d + u'%mul,'0 - v + %s'%D])
    st=['v = '+e]
    W=['d = n','d = 0','d = n d = 0','k = 1','k = 0','k = 1 k = 0','u = u + 1','u = d','v = v','if i == 3 { d = n }','if i == 2 { v = 1 }','if d == n { break }','if i == 1 { k = 1 }','d = s[k]','d = s[1]','v = v + 1','s[0] = n','x = x + d','defer bump(mut k)']
    pre=[r.choice(W) for _ in range(r.choice([0,0,1,1,2]))]; post=[r.choice(W) for _ in range(r.choice([0,0,1,1,2]))]
    if r.random()<.4:
        x=r.choice([('d','d = n','d = 0'),('d','d = n','if d > 9 { d = 1 }'),('d','d = s[1]','d = u'),('s[k]','k = 1','k = 0'),('s[k]','k = 1','if i < 30 { k = 0 }'),('d','if i == 1 { d = n }','d = 0')])
        e=e.replace(D,x[0]); lim=lim.replace(D,x[0]); st=['v = '+e]; pre=[x[1]]+(pre if r.random()<.2 else []); post=[x[2]]
    guard='if %s %s %d { %s }'%(meas,g,K,r.choice(['break','break','return v','d = n break']))
    body=([r.choice(W)] if r.random()<.1 else [])+(['if d == 77 { break }'] if r.random()<.1 else [])+[guard]+pre+st+post
    body.insert(r.randint(1,len(body)) if r.random()<.08 else len(body),'i += 1')
    v0=r.choice([0,0,0,1,9,hi//2,hi,-1 if sgn else 2]); i0=r.choice([0,0,0,1,5])
    loop='while i < 60 and %s { c += 1 if c > 70 { return 3 } %s }'%(lim,' '.join(body)) if False else 'while i < 60 and %s { %s }'%(lim,' '.join(body))
    if r.random()<.15: loop='mut o = 0 while o < 2 { o += 1 %s %s }'%(r.choice(['v = 0','i = 0','']),loop)
    if r.random()<.1: loop='if n != 3 { %s }'%loop
    return T,'fn f%d(s: mut []%s, n: %s) -> %s { mut i: usize = %d mut k: usize = 0 mut v: %s = %d mut u: %s = 0 mut x: %s = 0 mut d: %s = %s %s %s if v < 1 { return 1 } return v }\n'%(k,T,T,T,i0,T,v0,T,T,T,r.choice(['0','0','n','1']),'let st = i '+('i = i + 1 ' if r.random()<.08 else '') if base else '',loop)
def prog(r,nf):
    o=[HEAD]; c=0; t=[]
    for k in range(nf):
        T,s=func(r,k); o.append(s); lo,hi=LIM[T]
        for _ in range(4):
            a,b,n=(r.choice([0,0,1,5,7,9,9,48,57,100,hi,hi//2,lo if r.random()<.3 else 9]) for _ in range(3)); mid=r.choice([0,9,5,57])
            t.append('test "t%d" { mut b = [64]%s { repeat %d } b[0] = %d b[1] = %d print(f%d(mut b[0..], %d)) }\n'%(c,T,mid,a,b,k,n)); c+=1
    return ''.join(o+t)


def main(argv=None):
    parser = harness.arguments(argparse.ArgumentParser(description=__doc__.split("\n")[0]))
    parser.add_argument("--functions", type=int, default=30, help="functions per program (default 30), four tests each")
    options = parser.parse_args(argv)
    work, temporary = harness.work_directory(options.work)
    count = harness.compare_backends(lambda r: prog(r, options.functions), options.seeds, options.seconds,
                                     options.backends.split(","), work, "sums")
    return harness.finish(count, work, temporary)


if __name__ == "__main__":
    sys.exit(main())
