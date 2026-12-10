"""Executed Wasm cost of prebuilt modules on the binary-trees medium input.

    python3 benchmarks/programs/reserve-proof-proto/wasm_counts.py . OUT a.wasm b.wasm ...
Paths are relative to OUT. Same runner and cost formula as bench_changed's
programs probe. Patched C is linked with the flags of uni.py's Clang Wasm build:
    clang -std=c11 -O2 -g -ffp-contract=off -fno-fast-math -Wall -Werror -Wno-unused-variable -Wno-unused-function V.c \
        --target=wasm32 -ffreestanding -fno-builtin -nostdlib -Wl,--no-entry -Wl,--export-memory -Wl,--export=uni_run -o V.wasm
"""
import base64, importlib.util, json, subprocess, sys
from pathlib import Path
tree, S = Path(sys.argv[1]), Path(sys.argv[2])
sys.path.insert(0, str(tree))
import benchmark_programs as programs, wasm_instruction_profile as profile, bench_changed
runner = S/'runner.mjs'; runner.write_text(bench_changed.PROGRAM_RUNNER)
case = {c.name: c for c in programs.GENERATORS['binary-trees']()}['medium']
(S/'input_medium').write_bytes(case.data)
res = {'input': case.data.decode()}
for name in sys.argv[3:]:
    binary = (S/name).read_bytes()
    module, blocks, functions = profile.instrument(binary)
    inst = S/(name.replace('/','_')+'.inst.wasm'); inst.write_bytes(module)
    done = subprocess.run(['node', *profile.NODE_FLAGS, str(runner), str(tree/'wasm-runtime.mjs'), str(inst), str(S/'input_medium'), str(len(blocks)), ','.join(map(str, functions))], capture_output=True, text=True, timeout=600)
    if done.returncode: res[name] = 'FAIL ' + done.stderr[-500:]; continue
    r = json.loads(done.stdout); out = base64.b64decode(r['stdout'])
    total = sum(sum(b['classes'].values()) * int(n) for b, n in zip(blocks, r['blocks']))
    weight = sum(b['op_weight'] * int(n) for b, n in zip(blocks, r['blocks']))
    cb, fb = (sum(map(int, r[k])) for k in ('copy_bytes', 'fill_bytes'))
    res[name] = {'executed_total': total, 'op_weight': weight, 'copy_bytes': cb, 'fill_bytes': fb, 'cost': total + weight + (cb + fb) / bench_changed.BYTES_PER_INSTRUCTION, 'oracle_match': (r['status'], out) == (case.status, case.stdout)}
print(json.dumps(res, indent=1))
