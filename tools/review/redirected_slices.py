"""Random programs over redirected mut slices, with a memory model.

A program redirects two mut slice parameters to buffers, arrays and record
fields, takes views and writers of them, then grows, replaces and writes the
storage. The model (G.model) knows for every view its storage, that storage's
version and its write count, and computes the result the program must print.

- The model sees a stale access (Bad): the checker must refuse the program.
  An accepted one is a finding and is kept as stale<seed>.crk.
- The model sees none: with --run, the accepted programs must print the
  model's result on the interpreter, native, an AddressSanitizer build of the
  emitted C, Clang Wasm and Direct Wasm.

    python3 tools/review/redirected_slices.py --seeds 0:200
    python3 tools/review/redirected_slices.py --seeds 0:200 --run --batch 20

A seed always gives the same program. Exit code 1 means a finding.
They test the rule that closed findings 1 to 4 of docs/status/safety-review.md.
"""
import argparse
import collections
import os
import random
import re
import shutil
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.review import harness

PRE='''import "base:mem"
import "core:option"
type W { rows: Buffer(u8), arr: [8]u8 }
type Cur { text: []u8, at: usize }
fn mk(n: usize, v: i32) -> Buffer(u8) { mut h = system_allocator() return buffer_fill(mut h, n, v as u8) catch { return mk(n, v) } }
fn mkw(v: i32) -> W { let b = (v + 1) as u8 return W { rows: mk(8, v), arr: [8]u8 { b, b, b, b, b, b, b, b } } }
fn sum(b: []u8) -> i32 { mut n: i32 = 0 mut k: i32 = 1 for x in b { n += x as i32 * k k += 1 } return n }
fn put(b: mut []u8, v: i32) { b[0] = v as u8 b[b.len - 1] = (v + 1) as u8 }
fn grow(b: mut Buffer(u8)) { buffer_grow(mut b, b.len * 2 + 60) catch { return } }
fn push(b: mut Buffer(u8), v: i32) { buffer_push(mut b, v as u8) catch { return } }
fn tail(a: []u8) -> []u8 { return a[1..] }
fn turn(b: mut []u8, v: i32) { mut z = [4]u8 { 1, 2, 3, 4 } if v % 2 == 0 { b = z[0..] } b[0] = v as u8 b = b[1..] b[0] = (v + 2) as u8 }
type Wr { out: mut []u8, n: i32 }
type W2 { l: mut []u8, out: mut []u8, n: i32 }
fn wof(out: mut []u8) -> Wr { return Wr { out, n: 3 } }
fn pw(w: mut Wr, v: i32) { w.out[0] = v as u8 w.n += 1 }
fn cu(text: []u8) -> Cur { return Cur { text, at: 0 } }
fn each(callee: ref fn()) { callee() }
'''
class Bad(Exception): pass
class M:
    def __init__(s,n,v): s.b=[v]*n; s.gen=0; s.wr=0; s.alive=True; s.arr=False; s.cap=n
class G:
    def __init__(g,seed):
        g.r=random.Random(seed); g.k=0; g.nf=0; g.body=g.block([('e0','E')],[],['out','alt'],0,g.r.randrange(6,18))
    def nm(g,p): g.k+=1; return p+str(g.k)
    def places(g,own):
        o=[]
        for x,k in own: o+= [x+'.rows',x+'.arr'] if k=='W' else [x]
        return o
    def block(g,vs,own,ds,depth,n):
        r=g.r; vs=list(vs); own=list(own); out=[]
        for _ in range(n):
            z=r.random(); pl=g.places(own)
            if z<.12 and own and r.random()<.75:
                w=[x for x,y in vs if y=='X']; q=r.random()
                if q<.45 or not w: x=g.nm('w'); src=r.choice(ds+ds+pl+[y+'.out' for y in w]); out.append(('wr',x,src,r.randrange(0,2),r.choice(['rec','rec','fn','two'] if src in ds else ['fn']),r.choice(ds))); vs.append((x,'X'))
                elif q<.75: out.append(('put',r.choice(w)+'.out',r.randrange(1,90),r.choice('eewpc')))
                elif q<.85: out.append(('red',r.choice(ds),r.choice(w)+'.out',r.randrange(0,2)))
                else: out.append(('formut',r.choice(ds+ds+[y+'.out' for y in w]+pl),r.randrange(1,60),g.block(vs,own,ds,depth+1,r.randrange(0,3)) if depth<2 else []))
            elif z<.18 or not own: k=r.choice('WWBA'); x=g.nm('m'); own.append((x,k)); out.append(('new',x,k,r.randrange(1,90)))
            elif z<.33:
                d=r.choice(ds); src=r.choice(pl+ds) if r.random()<.93 else 'e0'; out.append(('red',d,src,r.randrange(0,2)))
            elif z<.45: out.append(('put',r.choice(ds+ds+pl),r.randrange(1,90),r.choice('epct')))
            elif z<.57:
                b=[p for p in pl if not p.endswith('.arr') and dict(own)[p.split('.')[0]]!='A']
                if b: out.append((r.choice(['grow','grow','push','rows']),r.choice(b),r.randrange(1,90)))
            elif z<.60:
                a=[p for p in pl if p.endswith('.arr') or dict(own)[p.split('.')[0]]=='A']
                if a: out.append(('arr',r.choice(a),r.randrange(1,90)))
            elif z<.70:
                v=g.nm('v'); t=r.choice('VVC'); out.append(('view',v,t,r.choice(ds+pl+[x for x,y in vs if y=='V' or y=='E']),r.randrange(0,2),r.random()<.3)); vs.append((v,t))
            elif z<.80 and depth<2:
                k=r.choice(['if','if','loop','for','ret'])
                b1=g.block(vs,own,ds,depth+1,r.randrange(1,4))
                if k=='if': out.append(('if',r.choice(['n % 2 == 0','true','n < 0']),b1,g.block(vs,own,ds,depth+1,r.randrange(0,3)) if r.random()<.5 else []))
                elif k=='loop': out.append(('loop',r.randrange(1,4),b1,r.choice([None,None,'break','continue'])))
                elif k=='for': out.append(('for',r.choice(ds+pl),b1))
                else: out.append(('if',r.choice(['n % 3 == 0','n < 0']),b1+[('ret',)],[]))
            else:
                c=[(x,'D') for x in ds]*2+[(p,'D') for p in pl]+[(x+'.out','D') if y=='X' else (x,y) for x,y in vs]; x,t=r.choice(c); out.append(('use',x,t))
        for d in ds:
            if r.random()<.4: out.append(('use',d,'D'))
        return out
    def txt(g,b,ind=1):
        o=[]; p='    '*ind
        for s in b:
            k=s[0]
            if k=='new': o.append('mut %s = %s'%(s[1],{'W':'mkw(%d)','B':'mk(8, %d)','A':'[8]u8 { repeat %d }'}[s[2]]%s[3]))
            elif k=='red': o.append('%s = %s[%d..]'%(s[1],s[2],s[3]))
            elif k=='wr':
                _,x,src,a,h,s2=s; e='%s[%d..]'%(src,a)
                o.append('mut %s = '%x+{'rec':'Wr { out: %s, n: 1 }'%e,'fn':'wof(mut %s)'%e,'two':'W2 { l: %s[0..], out: %s, n: 1 }'%(s2,e),'fwd':'wof(mut %s)'%e}[h])
            elif k=='formut': o.append('for mut q%d in %s {'%(ind+5,s[1])); o.append('    q%d += 1'%(ind+5)); o+=g.txt(s[3]); o.append('    q%d = %d'%(ind+5,s[2])); o.append('}')
            elif k=='put':
                _,d,v,m=s
                o.append({'w':'pw(mut %s, %d)'%(d[:-4],v),'e':'%s[0] = %d'%(d,v),'p':'put(mut %s[0..], %d)'%(d,v),'c':'each(fn [mut %s]() { %s[0] = %d })'%(d,d,v) if '.' not in d else 'each(fn [mut %s]() { %s[0] = %d })'%(d.split('.')[0],d,v),'t':'turn(mut %s[0..], %d)'%(d,v)}[m])
            elif k=='grow': o.append('grow(mut %s)'%s[1])
            elif k=='push': o.append('push(mut %s, %d)'%s[1:])
            elif k=='rows': o.append('%s = mk(8, %d)'%s[1:] if '.' in s[1] else 'grow(mut %s)'%s[1])
            elif k=='arr': o.append('%s = [8]u8 { repeat %d }'%s[1:])
            elif k=='view':
                _,v,t,src,a,h=s; e='%s[%d..]'%(src,a)
                if h: e='tail(%s)'%e
                o.append('let %s = %s'%(v,e if t=='V' else 'cu(%s)'%e))
            elif k=='if':
                o.append('if %s {'%s[1]); o+=g.txt(s[2]); 
                if s[3]: o.append('} else {'); o+=g.txt(s[3])
                o.append('}')
            elif k=='loop': o.append('for i in 0..%d {'%s[1]); o+=g.txt(s[2]); o+=['    n += 1'] if 1 else []; o+=['    if n %% 2 == 1 { %s }'%s[3]] if s[3] else []; o.append('}')
            elif k=='for': x='q%d'%ind; o.append('for %s in %s {'%(x,s[1])); o.append('    n = (n + %s as i32) %% 9973'%x); o+=g.txt(s[2]); o.append('}')
            elif k=='ret': o.append('return n')
            elif k=='use': o.append('n = (n + sum(%s)) %% 9973'%{'D':'%s[0..]','V':'%s','E':'%s','C':'%s.text'}[s[2]]%s[1] if 0 else 'n = (n + sum(%s)) %% 9973'%({'D':'%s[0..]','V':'%s','E':'%s','C':'%s.text'}[s[2]]%s[1]))
        return [p+x if ind==1 else '    '+x for x in o]
    def source(g,sfx=''):
        return 'fn us%s(out: mut []u8, alt: mut []u8, e0: []u8) -> i32 {\n    mut n: i32 = 1\n%s\n    return n\n}\nfn go%s() -> i32 { mut a = mk(8, 41) mut b = [8]u8 { repeat 42 } let c = mk(8, 43) let r = us%s(mut a[0..], mut b, c[0..]) return (r * 7 + sum(a[0..]) + sum(b) + sum(c[0..])) %% 9973 }\n'%(sfx,'\n'.join(g.txt(g.body)),sfx,sfx)
    # ---- model: a descriptor is (M, gen, lo, len, writable, wr)
    def model(g):
        g.kind=None; g.n=1; g.two={}; a,b,c=M(8,41),M(8,42),M(8,43); g.fuel=3000
        E={'out':[a,0,0,8,True,None],'alt':[b,0,0,8,True,None],'e0':[c,0,0,8,False,None]}; g.arrcopy=False
        def bad(why):
            if g.kind is None: g.kind=why
            raise Bad(why)
        def get(p):
            v=E[p]
            if isinstance(v,M): return [v,v.gen,0,len(v.b),True,None]
            m,gn,lo,ln,w,wr=v
            if not m.alive: bad('dead '+('desc' if wr is None else 'view'))
            if m.gen!=gn: bad('moved '+('desc' if wr is None else 'view'))
            if wr is not None and wr!=m.wr: bad('changed view')
            return v
        def rd(v): return sum(x*(i+1) for i,x in enumerate(v[0].b[v[2]:v[2]+v[3]]))
        def wr(v,i,x):
            if v[3]<=i: raise IndexError
            if not v[4]: bad('write to read-only')
            v[0].b[v[2]+i]=x; v[0].wr+=1
        def cut(v,k):
            if v[3]<k: raise IndexError
            return [v[0],v[1],v[2]+k,v[3]-k,v[4],v[5]]
        class Ret(Exception): pass
        class Brk(Exception): pass
        class Cnt(Exception): pass
        def go(b):
            made=[]
            try:
                for s in b:
                    g.fuel-=1
                    if g.fuel<0: raise RecursionError
                    k=s[0]
                    if k=='new':
                        if s[2]=='W': E[s[1]+'.rows']=M(8,s[3]); E[s[1]+'.arr']=M(8,s[3]+1); made+=[s[1]+'.rows',s[1]+'.arr']
                        else: E[s[1]]=M(8,s[3]); E[s[1]].arr=s[2]=='A'; made.append(s[1])
                    elif k=='red': E[s[1]]=cut(get(s[2]),s[3])[:5]+[None]
                    elif k=='put':
                        _,d,v,m=s; w=get(d)
                        if m=='w' and 'W2' in str(g.two.get(d[:-4])): raise IndexError
                        if not w[4]: bad('write to read-only')
                        if m=='p': wr(w,0,v); wr(w,w[3]-1,v+1)
                        elif m=='t':
                            if v%2: wr(w,0,v); wr(w,1,v+2)
                        else: wr(w,0,v)
                    elif k=='wr': get(s[5]) if s[4]=='two' else 0; g.two[s[1]]='W2' if s[4]=='two' else ''; E[s[1]+'.out']=cut(get(s[2]),s[3])[:5]+[None]
                    elif k=='formut':
                        v=list(get(s[1])); E['@%d'%id(s)]=v
                        if not v[4]: bad('write to read-only')
                        for i in range(v[3]): w=get('@%d'%id(s)); wr(w,i,(w[0].b[w[2]+i]+1)%256); go(s[3]); w=get('@%d'%id(s)); wr(w,i,s[2])
                    elif k in('grow','push','rows'):
                        m=E[s[1]]
                        if k=='rows' and '.' in s[1]: E[s[1]]=M(8,s[2]); m.alive=False; E[s[1]].gen=m.gen+1
                        elif k=='push':
                            m.gen+=1
                            if len(m.b)==m.cap: m.cap=max(m.cap*2,1)
                            m.b.append(s[2])
                        else: m.gen+=1; m.cap=max(m.cap,len(m.b)*2+60)
                    elif k=='arr': m=E[s[1]]; m.b[:]=[s[2]]*8; m.wr+=1; g.arrcopy=True
                    elif k=='view':
                        v=cut(get(s[3]),s[4]+(1 if s[5] else 0)); v[4]=False; v[5]=v[0].wr; E[s[1]]=v
                    elif k=='if': go(s[2] if (g.n%2==0 if s[1]=='n % 2 == 0' else g.n%3==0 if s[1]=='n % 3 == 0' else s[1]=='true') else s[3])
                    elif k=='loop':
                        for _ in range(s[1]):
                            go(s[2]); g.n+=1
                            if s[3] and g.n%2==1:
                                if s[3]=='break': break
                    elif k=='for':
                        v=list(get(s[1]))
                        if s[1].endswith('.arr') or (s[1] in E and isinstance(E[s[1]],M) and E[s[1]].arr): q=M(0,0); q.b=list(v[0].b); v[0]=q; v[1]=0
                        v[5]=v[0].wr; E['@%d'%id(s)]=v
                        for i in range(v[3]):
                            get('@%d'%id(s)); g.n=(g.n+v[0].b[v[2]+i])%9973; go(s[2])
                    elif k=='ret': raise Ret
                    elif k=='use': g.n=(g.n+rd(get(s[1])))%9973
            finally:
                for x in made:
                    if not isinstance(E[x],M): continue
                    E[x].alive=False
        try: go(g.body)
        except Ret: pass
        return (g.n*7+rd([a,0,0,8])+rd([b,0,0,8])+rd([c,0,0,8]))%9973


def program(seed):
    """(source, expected result or None, why the model calls it stale or None, generator)."""
    g = G(seed)
    source = PRE + g.source() + "fn main() { print(go()) }\n"
    try:
        return source, g.model(), None, g
    except Bad as stale:
        return source, None, str(stale), g
    except (IndexError, RecursionError):
        return source, None, "skip", g  # the program would trap, or the model ran out of fuel


def check(seeds, seconds, work, report=print):
    """Checker verdict against the model for each seed; the clean accepted seeds with their results."""
    count = collections.Counter()
    refusals = collections.Counter()
    accepted = []
    end = time.time() + seconds
    for seed in seeds:
        if time.time() > end:
            break
        source, expected, stale, g = program(seed)
        count["seeds"] += 1
        if stale == "skip":
            count["skipped"] += 1
            continue
        code, message = harness.verdict(source, work / "candidate.crk")
        if code == "ok" and stale:
            count["stale_accepted"] += 1
            report("!! stale access accepted:", stale, "seed", seed)
            (work / f"stale{seed}.crk").write_text(source)
        elif code == "ok":
            count["clean_accepted"] += 1
            accepted.append((seed, expected))
        else:
            count["stale_refused" if stale else "clean_refused"] += 1
            refusals[(stale or "clean", code, re.sub(r"'\w+'|\b[a-z]\d+\b", "#", message)[:100])] += 1
    (work / "candidate.crk").unlink(missing_ok=True)
    return count, refusals, accepted


def run_batch(items, work, tag, wasm, asan, report=print):
    """Build the accepted programs of a batch as one file and compare every backend with the model."""
    path, output = work / f"batch{tag}.crk", work / f"batch{tag}.out"
    shutil.rmtree(output, ignore_errors=True)
    path.write_text(PRE + "".join(G(seed).source(f"_{seed}") for seed, _ in items)
                    + "fn main() {\n" + "\n".join(f"    print(go_{seed}())" for seed, _ in items) + "\n}\n")
    results = {}
    code, out, err = harness.sh([*harness.CRANK, "build", path, "-o", output, "--target", "native"])
    if code:
        report("!! BUILD", (out + err)[-300:])
        return 1
    results["native"] = harness.sh([output / "program"])
    if asan:
        cache = output / ".native-cache"
        units = sorted(cache.glob("*.c"))
        code, out, err = harness.sh(["clang", "-O1", "-g", "-w", "-fsanitize=address,undefined",
                                     "-fsanitize-address-use-after-return=always", "-pthread", "-I", cache, *units,
                                     "-lm", "-o", output / "san"])
        results["asan"] = (code, "", err[-300:]) if code else harness.sh(
            [output / "san"], env={**os.environ, "ASAN_OPTIONS": "detect_stack_use_after_return=1"})
    shutil.rmtree(output, ignore_errors=True)
    results["interpreter"] = harness.sh([*harness.CRANK, "run", "--steps", "400000000", path])
    if wasm:
        for backend in ("wasm", "direct-wasm"):
            results[backend] = harness.sh([*harness.CRANK, "run", "--backend", backend, path])
    bad = 0
    for backend, (code, out, err) in results.items():
        got = out.split()
        for at, (seed, expected) in enumerate(items):
            if at >= len(got):
                report("!! STOP", backend, code, "at seed", seed, err[-200:])
                bad += 1
                break
            if got[at] != str(expected):
                report("!! DIFF", backend, "seed", seed, "want", expected, "got", got[at])
                bad += 1
    if not bad:
        path.unlink()
    return bad


def main(argv=None):
    parser = harness.arguments(argparse.ArgumentParser(description=__doc__.split("\n")[0]))
    parser.add_argument("--run", action="store_true", help="also run the accepted programs on the backends")
    parser.add_argument("--batch", type=int, default=20, help="accepted programs per built file (default 20)")
    parser.add_argument("--no-asan", action="store_true", help="skip the AddressSanitizer build")
    options = parser.parse_args(argv)
    work, temporary = harness.work_directory(options.work)
    work.mkdir(parents=True, exist_ok=True)
    start = time.time()
    count, refusals, accepted = check(options.seeds, options.seconds, work)
    for key, number in refusals.most_common(22):
        print("  ", number, key)
    if options.run:
        wasm = [name for name in options.backends.split(",") if name != "native"]
        for at in range(0, len(accepted), options.batch):
            if time.time() - start > options.seconds:
                break
            count["differences"] += run_batch(accepted[at:at + options.batch], work, at, bool(wasm), not options.no_asan)
            count["programs_run"] += len(accepted[at:at + options.batch])
    return harness.finish(dict(count), work, temporary)


if __name__ == "__main__":
    sys.exit(main())
