"""Random programs for the bounds checks that compiled code leaves out.

Each seed is one file of functions over slices, with indexes that are tested,
changed by calls, deferred calls, labelled loops and wrapping arithmetic, and
tests that call them at and past the limits. The interpreter checks every index;
a backend that gives another result for a test removed a check it needed.
These programs report finding 6 of docs/status/safety-review.md on f31bb101.

    python3 tools/review/bounds_programs.py --seeds 0:20 --backends native,direct-wasm

A seed always gives the same program. Exit code 1 means a difference was found;
the program stays in --work and the function and its test are printed.
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.review import harness

HEAD='''error Bad { no = "no" }
type R { i: usize, n: usize }
fn bump(i: mut usize, m: usize) { i = m }
fn dec(i: mut usize) { if i > 0 { i -= 1 } }
fn touch(i: mut usize, m: usize) -> bool { i = m return true }
fn last(s: []u8, n: usize) -> usize { if n < s.len { return n } return s.len - 1 }
fn chk(n: usize) -> Bad!usize { if n == 2 { fail Bad.no } return n }
fn show(a: usize, b: usize, c: usize, d: usize) { print(a, b, c, d) }
'''
BIG=['18446744073709551615','18446744073709551614','9223372036854775807']
class G:
    def __init__(g,r): g.r=r; g.n=0; g.lab=[]; g.depth=0; g.lets=[]; g.defer=False
    def new(g,p): g.n+=1; return p+str(g.n)
    def iv(g): return g.r.choice(['i','i','i','j','j','r.i'])
    def v(g): return g.r.choice(['s','s','s','t','w'])
    def k(g): return g.r.choice([0,1,1,1,2,2,3,4])
    def idx(g):
        x=g.r.random(); i=g.iv()
        if x<.5: return i
        if x<.72: return '%s + %d'%(i,g.k())
        if x<.9: return '%s - %d'%(i,g.k())
        if x<.95: return 'i + j'
        return str(g.k())
    def cond(g,d=0):
        r=g.r; x=r.random(); i=g.iv(); v=g.v(); c=r.choice(['<','<','<','<=','>','>=','==','!='])
        if d<2 and x<.22: return '(%s %s %s)'%(g.cond(d+1),r.choice(['and','and','or']),g.cond(d+1))
        if x<.27: return '!(%s)'%g.cond(2)
        if x<.50: return '%s %s %s.len'%(i,c,v)
        if x<.60: return '%s + %d %s %s.len'%(i,g.k(),c,v)
        if x<.66: return '%s.len %s %s.len'%(v,c,g.v())
        if x<.70: return '%s.len %s %d'%(v,c,g.k()+1)
        if x<.77: return '%s %s %s'%(i,c,r.choice(['1','2','3','4','4']+BIG[:2]))
        if x<.80: return '%d %s %s'%(g.k(),c,i)
        if x<.84: return '%d %s %s.len - %s'%(g.k(),r.choice(['<','<=']),v,i)
        if x<.88 and g.lets: return '%s + %d %s %s'%(g.iv(),g.k(),r.choice(['<','<=']),r.choice(g.lets))
        if x<.91: return '%s[%s] < 9'%(v,g.iv())
        if x<.93: return 'touch(mut %s, %s)'%(g.iv(),r.choice(['m','q','1']))
        return '%s %s %s'%(i,c,g.iv())
    def exit(g):
        o=['return 0']
        if g.lab:
            o+=['break','continue']*2+['%s %s'%(r,l) for r in('break','continue') for l in g.lab]*2
        return g.r.choice(o)
    def block(g,n,end=False):
        keep=len(g.lets); g.depth+=1
        out=[g.stmt() for _ in range(g.r.randint(1,n))]
        g.depth-=1; del g.lets[keep:]
        if end: out.append(g.exit())
        return ' '.join(out)
    def stmt(g):
        r=g.r; x=r.random(); i=g.iv()
        if g.depth>3 and .36<x<.72: x/=3
        if x<.17 or x>.95:
            v=g.v(); mid=g.stmt()+' ' if r.random()<.3 and g.depth<4 else ''
            if r.random()<.15: return 'acc += %s[%s] as usize'%(v,g.idx())
            k=g.k(); c='%s + %d < %s.len'%(i,k,v) if k else '%s %s %s.len'%(i,r.choice(['<','<','<=']),v)
            if r.random()<.2: c='%s and %s'%(g.cond(1),c)
            if r.random()<.3: c='%s > 0 and %s'%(i,c); e='%s - 1'%i
            else: e=r.choice([i,'%s + %d'%(i,k)] if k else [i])
            q=r.random()
            if q<.6: return 'if %s { %sacc += %s[%s] as usize }'%(c,mid,v,e)
            if q<.8 and g.lab: return 'if !(%s) { %s } %sacc += %s[%s] as usize'%(c,g.exit(),mid,v,e)
            l=g.new('l'); f=g.new('c'); return 'mut %s: usize = 0 %s: while %s { %s += 1 if %s > 6 { return 5 } %sacc += %s[%s] as usize %s += %d }'%(f,l,c,f,f,mid,v,e,i,g.k())
        if x<.22: return 'w[%s] = %d'%(g.idx(),r.randint(0,12))
        if x<.31: return '%s = %s'%(i,r.choice(['m','q','0','1','2','s.len','t.len','s.len - 1','i + j','j','0']))
        if x<.33: return '%s = %s'%(i,r.choice(BIG))
        if x<.42: return '%s %s %d'%(i,r.choice(['+=','+=','-=']),g.k())
        if x<.46: return 'if !(%s) { %s }'%(g.cond(1),g.exit())
        if x<.60:
            c=g.cond(); a='if %s { %s }'%(c,g.block(3,r.random()<.45))
            if r.random()<.35: a+=' else { %s }'%g.block(2,r.random()<.35)
            return a
        if x<.70:
            l=g.new('l'); f=g.new('c'); g.lab.append(l)
            if r.random()<.6: h='mut %s: usize = 0 %s: while %s < %d { %s += 1 '%(f,l,f,r.randint(1,3),f)
            elif r.random()<.5: h='mut %s: usize = 0 %s: while %s { %s += 1 if %s > 6 { return 5 } '%(f,l,g.cond(1),f,f)
            else: h='%s: for %s in %s..%s { '%(l,f,r.choice(['0','1','2','3']),r.choice(['3','s.len','t.len']))
            b=g.block(4); g.lab.pop(); return h+b+' }'
        if x<.745 and g.depth<3:
            l=g.new('l'); f=g.new('c'); v=g.v(); w=lambda: r.choice(['%s = 0 '%i,'%s = 1 '%i,'%s = %s.len - 1 '%(i,v),''])+r.choice(['assert(%s < %s.len)'%(i,v),'if %s + 1 >= %s.len { return 7 }'%(i,v),'assert(%s <= %s.len)'%(i,v)]); a=w(); g.lab.append(l)
            b=g.block(2)+' '+r.choice(['while true { %s = m %s break } '%(i,g.stmt()),'%s '%g.stmt(),'if %s { %s = q %s } '%(g.cond(1),i,g.exit()),'while true { if %s { %s = m %s %s } break } '%(g.cond(1),i,r.choice(['continue','break']),l)])+w()
            g.lab.pop(); return '%s mut %s: usize = 0 %s: while %s < 2 { %s += 1 %s } acc += %s[%s] as usize'%(a,f,l,f,f,b,v,r.choice([i,i,'%s - 1'%i,'%s + 1'%i]))
        if x<.77: return r.choice(['bump(mut %s, %s)'%(i,r.choice(['m','q','0'])),'dec(mut %s)'%i])
        if x<.81:
            l=g.new('z'); s='let %s = %s.len - %s'%(l,g.v(),r.choice(['i','j'])); g.lets.append(l); return s
        if x<.84: l=g.new('y'); return 'let %s = last(%s, %s) acc += %s[%s] as usize'%(l,g.v(),i,g.v(),l)
        if x<.87: l=g.new('y'); return 'let %s = chk(%s) catch { %s }'%(l,i,g.exit())
        if x<.90: return 'defer bump(mut %s, %s)'%(r.choice(['i','j']),r.choice(['m','q']))
        if x<.93: return 'acc += a[%s] as usize'%g.idx()
        if x<.95: return 'r = R { i: %s, n: 1 }'%r.choice(['m','q','0','i'])
        return 'acc += %s[%s] as usize'%(g.v(),g.idx())
def func(r,k):
    g=G(r); b=' '.join(g.stmt() for _ in range(r.randint(3,8)))
    return 'fn f%d(s: []u8, t: []u8, w: mut []u8, a: [4]u8, m: usize, q: usize) -> usize { mut acc: usize = 0 mut i: usize = 0 mut j: usize = %s mut r = R { i: 0, n: 0 } %s show(acc, i, j, r.i) return acc }\n'%(k,r.choice(['0','1','m']),b)
def prog(r,nf,nt):
    o=[HEAD]+[func(r,k) for k in range(nf)]; c=0
    for k in range(nf):
        for _ in range(nt):
            ls,lt,lw=(r.choice([1,2,4,4,5,8]) for _ in range(3))
            m,q=(r.choice(['0','1','1','2','2','3','3','4','4','5','7','8','9',BIG[0],BIG[1],BIG[2]]) for _ in range(2))
            o.append('test "t%d" { let a = [%d]u8 { repeat 3 } let b = [%d]u8 { repeat 9 } mut c = [%d]u8 { repeat 1 } print(f%d(a[0..], b[0..], mut c[0..], [4]u8 { 1, 2, 3, 4 }, %s, %s)) print(c[0]) }\n'%(c,ls,lt,lw,k,m,q)); c+=1
    return ''.join(o)


def main(argv=None):
    parser = harness.arguments(argparse.ArgumentParser(description=__doc__.split("\n")[0]))
    parser.add_argument("--functions", type=int, default=30, help="functions per program (default 30)")
    parser.add_argument("--tests", type=int, default=4, help="tests per function (default 4)")
    options = parser.parse_args(argv)
    work, temporary = harness.work_directory(options.work)
    count = harness.compare_backends(lambda r: prog(r, options.functions, options.tests), options.seeds, options.seconds,
                                     options.backends.split(","), work, "bounds")
    return harness.finish(count, work, temporary)


if __name__ == "__main__":
    sys.exit(main())
