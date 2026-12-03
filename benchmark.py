"""Reproducible local measurements, not a cross-language performance claim."""
from pathlib import Path
import argparse
import ctypes
import json
import platform
import statistics
import time
from modules import compile_path
from ir import lower
from backend import build

ROOT = Path(__file__).resolve().parent

def measure(label, target="both"):
    report = {"label": label, "target": target, "python": platform.python_version(), "platform": platform.platform(), "cases": {}}
    out = ROOT / "outputs" / "benchmarks" / label
    for path in [ROOT/"examples"/"telemetry.uni", ROOT/"benchmarks"/"checksum.uni"]:
        frontend = []
        for _ in range(15):
            start = time.perf_counter()
            _, checker, diagnostics, _ = compile_path(path)
            if diagnostics: raise ValueError(diagnostics)
            ir = lower(checker)
            frontend.append((time.perf_counter()-start)*1000)
        result = {"frontend_median_ms": statistics.median(frontend), "frontend_samples_ms": frontend}
        for release in (False, True):
            mode = "release" if release else "debug"
            dest = out / path.stem / mode
            builds=[]
            for _ in range(3):
                start=time.perf_counter(); build(ir,dest,target=target,optimize=release)
                builds.append((time.perf_counter()-start)*1000)
            metrics={"build_median_ms":statistics.median(builds),"build_samples_ms":builds}
            if target in {"wasm","both"}: metrics["wasm_bytes"]=(dest/"module.wasm").stat().st_size
            if path.stem=="checksum" and target in {"native","both"}:
                library=ctypes.CDLL(str(dest/"module.so"))
                function=library.uni_workload; function.argtypes=[ctypes.c_int32]; function.restype=ctypes.c_int32
                timings=[]
                for _ in range(9):
                    start=time.perf_counter()
                    assert function(100000)==52800000
                    timings.append((time.perf_counter()-start)*1000)
                metrics.update({"native_median_ms":statistics.median(timings),"native_samples_ms":timings})
            result[mode]=metrics
        report["cases"][path.stem]=result
    out.mkdir(parents=True,exist_ok=True)
    (out/"report.json").write_text(json.dumps(report,indent=2)+"\n")
    print(json.dumps(report,indent=2))

if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("label")
    p.add_argument("--target",choices=["native","wasm","both"],default="both")
    args=p.parse_args();measure(args.label,args.target)
