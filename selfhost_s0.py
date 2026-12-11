#!/usr/bin/env python3
"""S0 go/no-go (docs/FAST-COMPILER.md): native selfhost parser vs Python parse.

    python3 selfhost_s0.py OUT_DIR all

Builds selfhost/parser-driver.uni and selfhost/parse-count-driver.uni with
--release into OUT_DIR, generates OUT_DIR/gen.uni (the largest scalar-subset
file under the parser's 65536-node budget), checks the native parse against
the tests/test_selfhost_parser.py oracle on it and on examples/ + tests/pass/,
and records executed instructions (native_instruction_profile.py) and wall
time of the native parse and the Python frontend parse.
"""
import json, statistics, subprocess, sys, time
from pathlib import Path
W = Path(__file__).resolve().parent; S = Path(sys.argv[1]).resolve(); PROG = S / 'parser-driver' / 'program'
sys.path.insert(0, str(W)); sys.path.insert(0, str(W / 'tests'))
from test_selfhost_parser import _python_tree, _flat_tree
from frontend import Parser

def generate(limit_nodes=65000):
    parts, nodes, i = [], 1, 0
    forms = [
        ('fn add_{i}(left:i32, right:i32)->i32 {{\n    let sum:i32 = left + right * {i}\n    return sum - 2\n}}\n', 11),
        ('fn ratio_{i}(x:f64)->f64 {{\n    let r:f64 = x / 1.5 + 3e4\n    return -r\n}}\n', 10),
        ('fn test_{i}(a:i32, b:i64)->bool {{\n    let ok = a < {i} and b != 0 or !true\n    return ok\n}}\n', 15),
        ('fn call_{i}(v:u32)->u32 {{\n    return add_{j}(v, {i}) % 7\n}}\n', 9),
    ]
    while True:
        text, _ = forms[i % 4]
        chunk = text.format(i=i, j=i - i % 4)
        tree, err = _python_tree(chunk)
        assert err is None, chunk
        def count(t): return 1 + sum(count(c) for c in t[4])
        n = count(tree) - 1
        if nodes + n > limit_nodes: break
        parts.append(chunk); nodes += n; i += 1
    return ''.join(parts)

def native(src_bytes):
    return subprocess.run([str(PROG)], input=src_bytes, capture_output=True, timeout=60)

def compare(src):
    try:
        expected, diag = _python_tree(src)
    except AssertionError:
        expected, diag = 'outside-subset', None
    except Exception as e:
        expected, diag = 'python-error', None
    run = native(src.encode('utf-8', 'replace'))
    if run.returncode != 0:
        return 'native-crash', run.stderr[-200:].decode('utf-8', 'replace')
    try:
        actual, error = _flat_tree(src, run.stdout)
    except Exception as e:
        return 'native-output-invalid', repr(e)[:200]
    if error is not None:
        if error[0] == 'E900': return 'native-E900', None
        if diag is not None and error[0] == diag.code: return 'match-error', None
        if expected == 'outside-subset': return 'native-error-outside-subset', error[0]
        return 'mismatch-error', (error, diag and diag.code)
    if expected == 'outside-subset': return 'native-accepts-outside-subset', None
    return ('match' if actual == expected else 'mismatch'), None

mode = sys.argv[2]
if mode == 'corpus':
    files = sorted(list((W / 'examples').rglob('*.uni')) + list((W / 'tests' / 'pass').rglob('*.uni')))
    results = {}
    for f in files:
        try: src = f.read_text()
        except UnicodeDecodeError: src = f.read_bytes().decode('latin-1')
        if not src.isascii():
            pass
        status, detail = compare(src)
        results[str(f.relative_to(W))] = [status, detail]
    summary = {}
    for s, _ in results.values(): summary[s] = summary.get(s, 0) + 1
    json.dump({'summary': summary, 'files': results}, open(S / 'corpus.json', 'w'), indent=1)
    print(json.dumps(summary))
elif mode == 'generate':
    src = generate()
    (S / 'gen.uni').write_text(src)
    status, detail = compare(src)
    print(len(src.encode()), 'bytes', status, detail)
elif mode == 'time':
    src = (S / 'gen.uni').read_text(); b = src.encode()
    py = []
    for _ in range(5):
        t = time.perf_counter(); p = Parser(src); p.program(); py.append(time.perf_counter() - t)
    nat = []
    for _ in range(5):
        t = time.perf_counter(); r = native(b); nat.append(time.perf_counter() - t); assert r.returncode == 0
    out = {'bytes': len(b), 'python_parse_s': py, 'native_wall_s': nat,
           'python_median_s': statistics.median(py), 'native_median_s': statistics.median(nat),
           'wall_ratio': statistics.median(py) / statistics.median(nat)}
    json.dump(out, open(S / 'timing.json', 'w'), indent=1); print(json.dumps(out))
elif mode == 'time-count':
    b = (S / 'gen.uni').read_bytes(); out = {}
    for name in ('parse-count-driver',):
        xs = []
        for _ in range(7):
            t = time.perf_counter(); r = subprocess.run([str(S / name / 'program')], input=b, capture_output=True); xs.append(time.perf_counter() - t); assert r.returncode == 0
        out[name] = {'wall_s': xs, 'median_s': statistics.median(xs)}
    json.dump(out, open(S / 'timing-count.json', 'w'), indent=1); print(json.dumps(out))
elif mode in ('py-parse', 'py-import'):
    src = (S / 'gen.uni').read_text()
    if mode == 'py-parse': Parser(src).program()
elif mode == 'all':
    def sh(*args, **kw): return subprocess.run(args, check=True, capture_output=True, text=True, cwd=W, **kw).stdout
    for name in ('parser-driver', 'parse-count-driver'):
        sh(sys.executable, 'uni.py', 'build', f'selfhost/{name}.uni', '--release', '--target', 'native', '-o', str(S / name))
    me = str(Path(__file__).resolve())
    for m in ('generate', 'corpus', 'time', 'time-count'):
        print(m, sh(sys.executable, me, str(S), m).strip())
    def icount(*cmd, data=None):
        args = [sys.executable, 'native_instruction_profile.py', *cmd, '--json']
        if data: args[2:2] = []
        return json.loads(sh(*args))['instructions']
    counts = {
        'native_parser_driver': icount(str(PROG), '--input', str(S / 'gen.uni')),
        'native_parse_count_driver': icount(str(S / 'parse-count-driver' / 'program'), '--input', str(S / 'gen.uni')),
        'python_parse': icount(sys.executable, me, str(S), 'py-parse'),
        'python_import': icount(sys.executable, me, str(S), 'py-import'),
    }
    counts['python_parse_only'] = counts['python_parse'] - counts['python_import']
    counts['instruction_ratio_parse_count'] = counts['python_parse_only'] / counts['native_parse_count_driver']
    counts['instruction_ratio_parser_driver'] = counts['python_parse_only'] / counts['native_parser_driver']
    json.dump(counts, open(S / 'icounts.json', 'w'), indent=1); print('icounts', json.dumps(counts))
