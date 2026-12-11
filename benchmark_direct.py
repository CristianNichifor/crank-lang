"""Local direct-Wasm measurements with separate emission and guest startup timers."""
from pathlib import Path
import argparse
import json
import platform
import statistics
import subprocess
import time
from modules import compile_path
from ir import lower
from direct_wasm import DirectWasmBackend, build as build_direct
from backend import build as build_reference

ROOT = Path(__file__).resolve().parent


def samples(action, count):
    values = []
    for _ in range(count):
        start = time.perf_counter()
        action()
        values.append((time.perf_counter() - start) * 1000)
    return {"median_ms": statistics.median(values), "samples_ms": values}


def measure(label):
    source = ROOT / "examples" / "direct-scalar.crk"
    dest = ROOT / "outputs" / "benchmarks" / label
    def frontend():
        _, checker, diagnostics, _ = compile_path(source)
        if diagnostics: raise ValueError(diagnostics)
        return lower(checker)
    frontend_times = samples(frontend, 15)
    ir = frontend()
    emission_times = samples(lambda: DirectWasmBackend(ir).generate(), 15)
    direct, reference = dest / "direct", dest / "clang"
    build_direct(ir, direct)
    build_reference(ir, reference, target="wasm")
    subprocess.run(["node", ROOT / "wasm-differential.mjs", reference, direct],
                   input=b"", check=True, capture_output=True, timeout=30)
    guest = r'''
const fs = require('node:fs');
const bytes = fs.readFileSync(process.argv[1]);
let start = performance.now();
const instance = new WebAssembly.Instance(new WebAssembly.Module(bytes));
const instantiate_ms = performance.now() - start;
start = performance.now();
for (let i=0; i<10000; ++i) {
  if (instance.exports.uni_factorial(10) !== 3628800) throw new Error('wrong result');
}
console.log(JSON.stringify({instantiate_ms, execute_10000_calls_ms:performance.now()-start}));
'''
    guest_results, host_times = [], []
    for _ in range(9):
        start = time.perf_counter()
        run = subprocess.run(["node", "-e", guest, direct / "module.wasm"],
                             check=True, capture_output=True, text=True, timeout=30)
        host_times.append((time.perf_counter() - start) * 1000)
        guest_results.append(json.loads(run.stdout))
    report = {"label": label, "source": str(source.relative_to(ROOT)),
        "python": platform.python_version(), "platform": platform.platform(),
        "node": subprocess.check_output(["node", "--version"], text=True).strip(),
        "frontend": frontend_times, "direct_emission": emission_times,
        "external_target_compile_link_ms": 0,
        "wasm_bytes": (direct / "module.wasm").stat().st_size,
        "node_process_total": {"median_ms": statistics.median(host_times), "samples_ms": host_times},
        "guest": {key: {"median_ms": statistics.median(row[key] for row in guest_results),
                        "samples_ms": [row[key] for row in guest_results]} for key in guest_results[0]},
        "notes": "Emission excludes frontend and file writes. Guest startup includes engine compilation and instantiation. Process total includes startup, input reads, guest startup, execution and output. One local scalar workload; not a general speed claim."}
    (dest / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("label")
    measure(parser.parse_args().label)
