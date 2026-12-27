"""Measure the same table scan under Wasmtime with both WASI backends."""
from importlib.metadata import version
import statistics
import subprocess
import sys
import time

from applications.table_store.bench.measure_scan import HERE, ROOT, sha256, verify_output


def _sample(wasmtime, engine, linker, module, folder, fixture, budget, fuel):
    """Use a fresh instance. Time only the WASI command, never compilation or validation."""
    output = folder / "wasm.out"
    with wasmtime.Store(engine) as store:
        config = wasmtime.WasiConfig()
        config.argv = ["table_store", "--memory", budget, fixture.name, "scan", "items"]
        config.preopen_dir(str(folder), ".")
        config.stdout_file = str(output)
        config.inherit_stderr()
        store.set_wasi(config)
        if fuel:
            store.set_fuel(fuel)
        instance = linker.instantiate(store, module)
        start = instance.exports(store)["_start"]
        began = time.perf_counter_ns()
        try:
            start(store)
        except wasmtime.ExitTrap as exit_:
            if exit_.code:
                raise RuntimeError(f"WASI scan exited with {exit_.code}") from exit_
        elapsed = time.perf_counter_ns() - began
        return output, fuel - store.get_fuel() if fuel else elapsed


def measure(folder, fixture, fixture_hash, expected, budget, runs):
    import wasmtime

    modules = {}
    report = {"wasmtime": version("wasmtime")}
    for backend in ("clang", "direct"):
        destination = folder / f"wasi-{backend}"
        subprocess.run([sys.executable, ROOT / "crank", "build", HERE.parent / "main.crk",
                        "--release", "--target", "wasm", "--wasm-backend", backend, "--wasi",
                        "-o", destination], check=True, stdout=sys.stderr)
        path = destination / "module.wasm"
        modules[backend] = path.read_bytes()
        report[backend] = {"module_bytes": len(modules[backend]), "sha256": sha256(path), "wall_ns": []}

    # Fuel instrumentation changes execution time. Measure it on another engine.
    for fuel in (0, 1 << 60):
        config = wasmtime.Config()
        config.consume_fuel = bool(fuel)
        engine = wasmtime.Engine(config)
        linker = wasmtime.Linker(engine)
        linker.define_wasi()
        compiled = {name: wasmtime.Module(engine, data) for name, data in modules.items()}
        for i in (range(2) if fuel else range(-1, runs)):
            for name in (reversed(compiled) if i % 2 else compiled):
                path, value = _sample(wasmtime, engine, linker, compiled[name], folder, fixture, budget, fuel)
                if sha256(fixture) != fixture_hash:
                    raise RuntimeError(f"{name}: fixture contents changed")
                verify_output(path, expected, name)
                row = report[name]
                if fuel:
                    if row.setdefault("fuel", value) != value:
                        raise RuntimeError(f"{name}: inconsistent fuel counts")
                elif i >= 0:
                    row["wall_ns"].append(value)
    for name in modules:
        report[name]["median_wall_ns"] = statistics.median(report[name]["wall_ns"])
    return report
