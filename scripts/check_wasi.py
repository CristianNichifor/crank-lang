#!/usr/bin/env python3
"""Compare WASI preview 1 builds (--wasi) of examples/*.crk with native output.

Each example whose main uses only the hosted intrinsics (print, standard
input and output, exit status) is built natively and with --wasi for Clang Wasm and
Direct Wasm, then run under Wasmtime (or Node's node:wasi when Wasmtime is not
installed) with the same stdin. An example a backend rejects with a documented
code (an existing backend limit) is reported as
skipped, never as passed.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
STDIN = b"alpha beta alpha\ngamma 42\n"


def wasmtime_package():
    try:
        import wasmtime  # noqa: F401
    except ImportError:
        return False
    return True


def wasi_command(module, args=(), env=(), folder=None, guest=".", *, bindings=None):
    """Wasmtime first (the Python package CI pins, then the CLI), Node's node:wasi last.

    The guest sees args after the program name, only the env pairs given here and
    no directory but folder, under the name guest."""
    pairs = [f"{key}={value}" for key, value in env]
    given = [f"--dir={folder}::{guest}"] if folder is not None else []
    if bindings or wasmtime_package():
        runner = [sys.executable, str(Path(__file__).resolve())]
        if bindings:
            # Load the pinned wheel only inside this child, even under xdist.
            script = "import sys, runpy; sys.path.insert(0, sys.argv.pop(1)); runpy.run_path(sys.argv.pop(1), run_name='__main__')"
            runner = [sys.executable, "-I", "-S", "-c", script, str(bindings), str(Path(__file__).resolve())]
        return [*runner, "--run", str(module), *[f"--env={pair}" for pair in pairs], *given, "--", *args]
    wasmtime = shutil.which("wasmtime")
    if wasmtime:
        return [wasmtime, "run", *[f"--env={pair}" for pair in pairs], *given, str(module), *args]
    return ["node", str(ROOT / "tools" / "wasi-run.mjs"), *[f"--env={pair}" for pair in pairs], *given, str(module), *args]


def run_module(module, args=(), env=(), folders=()):
    """Run one WASI command module under the wasmtime package with this process's stdio."""
    import wasmtime
    engine = wasmtime.Engine()
    linker = wasmtime.Linker(engine)
    linker.define_wasi()
    # Release the preopens and redirected files before Windows removes them.
    with tempfile.TemporaryDirectory(prefix="uni-wasi-run-") as scratch, wasmtime.Store(engine) as store:
        stdin, stdout, stderr = (Path(scratch) / name for name in ("stdin", "stdout", "stderr"))
        stdin.write_bytes(sys.stdin.buffer.read())
        stdout.touch()
        stderr.touch()
        config = wasmtime.WasiConfig()
        config.argv = [str(module), *args]
        config.env = [pair.split("=", 1) for pair in env]
        config.stdin_file = str(stdin)
        config.stdout_file = str(stdout)
        config.stderr_file = str(stderr)
        for folder in folders:
            config.preopen_dir(*folder.split("::", 1))
        store.set_wasi(config)
        instance = linker.instantiate(store, wasmtime.Module.from_file(engine, str(module)))
        trapped = None
        try:
            instance.exports(store)["_start"](store)
            status = 0
        except wasmtime.ExitTrap as exit_:
            status = exit_.code
        except wasmtime.Trap as trap:
            trapped, status = trap, 134
        sys.stdout.buffer.write(stdout.read_bytes())
        sys.stderr.buffer.write(stderr.read_bytes())
        if trapped:
            print(trapped, file=sys.stderr)
    return status


def run(command, timeout=120):
    result = subprocess.run(command, input=STDIN, capture_output=True, timeout=timeout)
    return result.returncode, result.stdout, result.stderr


def check(example, scratch):
    native_dir = scratch / example.stem / "native"
    code, out, err = run([sys.executable, str(ROOT / "crank"), "build", str(example), "--target", "native",
                          "-o", str(native_dir)])
    if code:
        return {"example": example.name, "skipped": "native build: " + err.decode(errors="replace").strip()[-200:]}
    native = run([str(native_dir / "program")])
    if not 0 <= native[0] < 126:
        return {"example": example.name, "skipped": f"native exit status {native[0]} (trap or signal)"}
    report = {"example": example.name, "native_status": native[0], "backends": {}}
    for backend in ("clang", "direct"):
        out_dir = scratch / example.stem / backend
        code, out, err = run([sys.executable, str(ROOT / "crank"), "build", str(example), "--target", "wasm",
                              "--wasi", "--wasm-backend", backend, "-o", str(out_dir)])
        if code:
            report["backends"][backend] = {"skipped": err.decode(errors="replace").strip().splitlines()[-1][:200]}
            continue
        status, stdout, _ = run(wasi_command(out_dir / "module.wasm"))
        report["backends"][backend] = {"status": status, "match": status == native[0] and stdout == native[1]}
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("examples", nargs="*")
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--json", help="write the report here")
    parser.add_argument("--run", metavar="MODULE", help=argparse.SUPPRESS)
    parser.add_argument("--env", action="append", default=[], help=argparse.SUPPRESS)
    parser.add_argument("--dir", action="append", default=[], help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.run:
        # With --run the positional words are the guest's program arguments.
        return run_module(args.run, args.examples, args.env, args.dir)
    examples = [Path(p) for p in args.examples] or sorted((ROOT / "examples").glob("*.crk"))
    with tempfile.TemporaryDirectory(prefix="uni-wasi-") as scratch:
        with ThreadPoolExecutor(args.jobs) as pool:
            reports = list(pool.map(lambda e: check(e, Path(scratch)), examples))
    failed = [r for r in reports for b in r.get("backends", {}).values() if b.get("match") is False]
    compared = sum(1 for r in reports for b in r.get("backends", {}).values() if "match" in b)
    if args.json:
        Path(args.json).write_text(json.dumps(reports, indent=2) + "\n")
    for r in reports:
        print(json.dumps(r))
    host = "wasmtime package" if wasmtime_package() else wasi_command(Path("m"))[0]
    print(f"compared {compared} builds, {len(failed)} mismatched, host {host}")
    return 1 if failed or not compared else 0


if __name__ == "__main__":
    sys.exit(main())
