"""Compiler rate: fresh checked C emission and full native builds, measured apart.

Each sample is one new compiler process writing to a new output folder, so no
session, object cache or earlier result can be reused. The two phases are

  emit    ./crank build FILE --emit c        (check and write C; no C compiler)
  native  ./crank build FILE --target native (check, write C, Clang, link)

The inputs are the files the compiler read: the module.d of an emission names
them, and lines, bytes and tokens are counted from those files on disk. The
generated workloads are those of benchmark_scalability.py, whose expected
output is computed in Python without reading any compiler result.

Wall time and peak memory depend on the machine; lines, bytes, tokens and
hashes do not. Sizes above 10,000 lines need --allow-large. Every measured
process runs under a POSIX address-space limit and a timeout.

Example (small, about a minute):
  python3 tools/bench/benchmark_compiler_rate.py --lines 2000 --output outputs/compiler-rate/local
"""
import json
import os
import sys


def _launch(config_path):
    """Run one bounded target process; write its status, clock and usage.

    This runs in its own small interpreter (-I -S), so the measured child is the
    only child and RUSAGE_CHILDREN is exactly that process and its descendants.
    """
    import resource
    import signal
    import subprocess
    import time
    with open(config_path, encoding="utf-8") as source:
        config = json.load(source)
    if config["cpu"] is not None:
        os.sched_setaffinity(0, {config["cpu"]})
    if config["address_space_bytes"] is not None:
        limit = config["address_space_bytes"]
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    scale = 1024 if sys.platform == "darwin" else 1  # macOS counts bytes, Linux KiB
    # The child starts from this launcher's own memory. ru_maxrss of the launcher would also
    # carry the high-water mark of the driver that started it, so Linux reads VmHWM instead.
    floor = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // scale
    try:
        with open("/proc/self/status", encoding="utf-8") as status_file:
            for line in status_file:
                if line.startswith("VmHWM:"):
                    floor = int(line.split()[1])
    except OSError:
        pass
    timed_out = False
    with open(config["stdout"], "wb") as out, open(config["stderr"], "wb") as err:
        started = time.perf_counter_ns()
        child = subprocess.Popen(config["args"], stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                 cwd=config["cwd"], start_new_session=True)
        try:
            status = child.wait(config["timeout"])
        except subprocess.TimeoutExpired:
            timed_out = True
            os.killpg(child.pid, signal.SIGKILL)
            status = child.wait()
        elapsed = time.perf_counter_ns() - started
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    result = {"status": status, "timed_out": timed_out, "elapsed_ns": elapsed,
              "user_seconds": usage.ru_utime, "system_seconds": usage.ru_stime,
              "peak_rss_kib": usage.ru_maxrss // scale, "launcher_floor_kib": floor}
    with open(config["result"], "w", encoding="utf-8") as target:
        json.dump(result, target)
    return 0


# The launcher must stay small: it leaves before the compiler-facing imports.
if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "--launch":
    try:
        raise SystemExit(_launch(sys.argv[2]))
    except MemoryError:
        sys.exit("address-space limit too small for the benchmark launcher")
    except (OSError, ValueError) as error:
        sys.exit(f"cannot launch bounded process: {error}")


import argparse
import hashlib
import platform
import re
import shutil
import statistics
import subprocess
from array import array
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.bench import benchmark_scalability as scaling

FORMAT = "crank.compiler-rate.v1"
SIZES = {"10k": 10_000, "50k": 50_000, "100k": 100_000, "500k": 500_000, "1m": 1_000_000}
LARGE_ABOVE = 10_000
PHASES = ("emit", "native")
BUNDLED = ("core", "base")
ENVIRONMENT = ("UNI_NATIVE_JOBS", "UNI_COMPILER_PROFILE", "PYTHONHASHSEED", "PYTHONDONTWRITEBYTECODE",
               "PYTHONPYCACHEPREFIX", "PYTHONOPTIMIZE", "SOURCE_DATE_EPOCH", "LANG", "LC_ALL")


class RateError(Exception):
    """A measurement that cannot be reported as valid."""


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def depfile_sources(text):
    """The prerequisites of the first rule of a make dependency file, in order."""
    rule = text.replace("\\\n", " ").split("\n", 1)[0]
    separator = re.search(r":(?=\s|$)", rule)
    if separator is None:
        raise RateError("dependency file has no rule")
    words = re.findall(r"(?:\\.|[^\s\\])+", rule[separator.end():])
    return [re.sub(r"\\(.)", r"\1", word).replace("$$", "$") for word in words]


def count_tokens(text):
    """Significant tokens by the compiler's own lexer: no whitespace, comments or end marker."""
    from crank_lang.frontend import frontend
    view = ([], array("I"))
    frontend.lex(text, _view=view, _lossless=False)
    return sum(token.kind != "eof" for token in view[0])


def source_metrics(paths, *, tokens=True):
    """Counts over the actual files. A path named twice is one file.

    physical_lines counts every line of every file once. unique_physical_lines
    counts distinct line texts over all the files, so generated repetition shows.
    """
    files = sorted({Path(path).resolve() for path in paths})
    held = hashlib.sha256()
    distinct = set()
    totals = {"files": len(files), "bytes": 0, "physical_lines": 0, "blank_lines": 0,
              "comment_only_lines": 0, "tokens": 0 if tokens else None, "bundled_files": 0,
              "bundled_physical_lines": 0}
    for path in files:
        data = path.read_bytes()
        held.update(f"{path}\0{len(data)}\0".encode() + data)
        lines = data.split(b"\n")
        if lines[-1] == b"":
            lines.pop()  # the newline ended the last line; it did not start another
        stripped = [line.strip() for line in lines]
        totals["bytes"] += len(data)
        totals["physical_lines"] += len(lines)
        totals["blank_lines"] += sum(not line for line in stripped)
        totals["comment_only_lines"] += sum(line.startswith(b"//") for line in stripped)
        distinct.update(lines)
        if any(path.is_relative_to(ROOT / name) for name in BUNDLED):
            totals["bundled_files"] += 1
            totals["bundled_physical_lines"] += len(lines)
        if tokens:
            totals["tokens"] += count_tokens(data.decode("utf-8"))
    totals["unique_physical_lines"] = len(distinct)
    totals["sha256"] = held.hexdigest()
    return totals


def _read(path):
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return None


def hardware():
    model = memory = None
    for line in (_read("/proc/cpuinfo") or "").splitlines():
        if line.startswith("model name"):
            model = line.split(":", 1)[1].strip()
            break
    for line in (_read("/proc/meminfo") or "").splitlines():
        if line.startswith("MemTotal:"):
            memory = int(line.split()[1])
            break
    affinity = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else None
    load = list(os.getloadavg()) if hasattr(os, "getloadavg") else None
    return {"platform": platform.platform(), "machine": platform.machine(),
            "cpu_model": model or platform.processor() or None, "logical_cpus": os.cpu_count(),
            "usable_cpus": affinity, "memory_total_kib": memory,
            "scaling_governor": _read("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor"),
            "load_average_at_start": load}


def toolchain():
    tools = {"python": {"path": sys.executable, "version": sys.version}}
    clang = shutil.which("clang")
    if clang:
        version = subprocess.run([clang, "--version"], capture_output=True, text=True)
        tools["clang"] = {"path": clang, "resolved": str(Path(clang).resolve()),
                          "version": version.stdout.splitlines()[0] if version.stdout else None}
    return tools


def checkout():
    commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True)
    status = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=ROOT,
                            capture_output=True, text=True)
    return {"commit": commit.stdout.strip() if commit.returncode == 0 else None,
            "tracked_changes": bool(status.stdout) if status.returncode == 0 else None}


def bytecode_state():
    """How many compiler sources have a bytecode file for this interpreter: a count, not a setting."""
    import importlib.util
    sources = [ROOT / "crank.py", *sorted((ROOT / "crank_lang").rglob("*.py"))]
    cached = sum(Path(importlib.util.cache_from_source(str(path))).is_file() for path in sources)
    return {"compiler_sources": len(sources), "with_bytecode_file": cached,
            "writes_disabled": bool(sys.dont_write_bytecode or os.environ.get("PYTHONDONTWRITEBYTECODE"))}


def phase_command(phase, source, out, *, release=False):
    args = [sys.executable, str(ROOT / "crank"), "build", str(source), "--target", "native"]
    args += ["--emit", "c"] if phase == "emit" else ["--native-artifact", "exe"]
    if release:
        args.append("--release")
    return [*args, "-o", str(out)]


def measure_process(args, folder, settings, *, timeout=None):
    """One bounded process through the launcher. The folder keeps its stdout and stderr."""
    folder.mkdir(parents=True, exist_ok=True)
    config = {"args": [str(arg) for arg in args], "cwd": str(ROOT),
              "timeout": settings["timeout_seconds"] if timeout is None else timeout,
              "address_space_bytes": settings["address_space_bytes"], "cpu": settings["cpu"],
              "stdout": str(folder / "stdout.txt"), "stderr": str(folder / "stderr.txt"),
              "result": str(folder / "process.json")}
    # Pass the environment through the process boundary only. Benchmark
    # artifacts can be published and must never contain the whole environment.
    write_json(folder / "launch.json", config)
    launcher = subprocess.run([sys.executable, "-I", "-S", str(Path(__file__).resolve()), "--launch",
                               str(folder / "launch.json")], env=settings["env"], capture_output=True, text=True)
    if launcher.returncode:
        raise RateError(f"launcher failed: {launcher.stderr.strip()}")
    result = json.loads((folder / "process.json").read_text(encoding="utf-8"))
    result["command"] = config["args"]
    return result


def _failure(result, folder, what):
    stderr = (folder / "stderr.txt").read_text(encoding="utf-8", errors="replace")
    reason = "timed out" if result["timed_out"] else f"status {result['status']}"
    return RateError(f"{what}: {reason}: {stderr.strip()[-2000:]}")


def _file_record(path):
    data = path.read_bytes()
    return {"bytes": len(data), "sha256": sha256(data)}


def validate_emit(out):
    """The emitted files exist and are whole; returns their hashes and the sources read."""
    record = {}
    for name in ("module.c", "module.h", "module.d"):
        path = out / name
        if not path.is_file() or path.stat().st_size == 0:
            raise RateError(f"emission did not write {name}")
        record[name] = _file_record(path)
    if not (out / "module.c").read_bytes().endswith(b"\n"):
        raise RateError("module.c is cut short")
    stray = sorted(path.name for path in out.iterdir() if path.name not in record)
    if stray:
        raise RateError(f"emission wrote more than C: {stray}")
    sources = depfile_sources((out / "module.d").read_text(encoding="utf-8"))
    return record, sources


def validate_native(out, workload, settings, folder):
    """A cold receipt, a linked program and, for a generated workload, its exact output."""
    program = out / scaling.PROGRAM
    if not program.is_file():
        raise RateError("native build did not link a program")
    receipt = json.loads((out / ".native-cache" / "build.json").read_text(encoding="utf-8"))
    reused = sum(bool(unit["reused"]) for unit in receipt["units"])
    if reused:
        raise RateError(f"fresh native build reused {reused} cached objects")
    record = {"artifacts": {name: _file_record(out / name) for name in (scaling.PROGRAM, "module.c", "module.h")},
              "native_units": len(receipt["units"]), "native_units_reused": reused,
              "compiler_command": receipt["command"]}
    if workload["expected_stdout"] is None:
        record["execution"] = {"ran": False, "reason": "a project input has no independent expected output"}
        return record
    run = measure_process([program], folder / "execution", settings, timeout=settings["run_timeout_seconds"])
    stdout = (folder / "execution" / "stdout.txt").read_text(encoding="utf-8", errors="replace")
    record["execution"] = {"ran": True, "status": run["status"], "timed_out": run["timed_out"],
                           "stdout_sha256": sha256(stdout.encode()), "matches_expected": stdout == workload["expected_stdout"]}
    if run["status"] != 0 or run["timed_out"] or stdout != workload["expected_stdout"]:
        raise RateError(f"program output differs from the independent result: {stdout[:200]!r}, "
                        f"expected {workload['expected_stdout']!r}")
    return record


def summarize(samples, inputs):
    seconds = [sample["elapsed_ns"] / 1e9 for sample in samples]
    median, best = statistics.median(seconds), min(seconds)
    summary = {"samples": len(samples), "median_seconds": median, "min_seconds": best, "max_seconds": max(seconds),
               "median_cpu_seconds": statistics.median(s["user_seconds"] + s["system_seconds"] for s in samples),
               "peak_rss_kib": max(sample["peak_rss_kib"] for sample in samples),
               "peak_rss_at_launcher_floor": any(s["peak_rss_kib"] <= s["launcher_floor_kib"] for s in samples)}
    for name in ("physical_lines", "unique_physical_lines", "bytes", "tokens"):
        if inputs.get(name) is not None:
            summary[f"{name}_per_second_median"] = inputs[name] / median
            summary[f"{name}_per_second_best"] = inputs[name] / best
    return summary


def run_phase(phase, workload, folder, settings, report_inputs):
    """Fresh samples of one phase. Returns the phase record; raises RateError when a sample is invalid."""
    record = {"samples": []}
    reference = None
    for index in range(settings["samples"]):
        sample_folder = folder / phase / f"sample-{index}"
        out = sample_folder / "out"
        if out.exists():
            raise RateError(f"{out} exists: a fresh sample needs a new folder")
        result = measure_process(phase_command(phase, workload["source"], out, release=settings["release"]),
                                 sample_folder, settings)
        record["samples"].append(result)
        if result["status"] != 0 or result["timed_out"]:
            raise _failure(result, sample_folder, f"{workload['name']} {phase} sample {index}")
        if phase == "emit":
            result["output"], sources = validate_emit(out)
            report_inputs(sources)
            stable = {name: result["output"][name]["sha256"] for name in ("module.c", "module.h")}
        else:
            result["output"] = validate_native(out, workload, settings, sample_folder)
            stable = {name: result["output"]["artifacts"][name]["sha256"] for name in ("module.c", "module.h")}
        if reference is None:
            reference = stable
        elif stable != reference:
            raise RateError(f"{workload['name']} {phase}: sample {index} emitted different C than sample 0")
        if not settings["keep_artifacts"]:
            shutil.rmtree(out)
    return record


def prepare_generated(label, lines, modules, folder):
    made = scaling.generate_workload(folder / "source", label, lines=lines, modules=modules)
    files = sorted(str(path.resolve()) for path in (folder / "source" / "bench").glob("*.crk"))
    return {"name": f"generated-{label}", "kind": "generated", "requested_lines": lines, "modules": made.modules,
            "source": str(made.source.resolve()), "expected_stdout": scaling.expected_output(made),
            "known_files": files}


def prepare_project(index, path):
    path = Path(path).resolve()
    source = path / "main.crk" if path.is_dir() else path
    if not source.is_file() or source.suffix != ".crk":
        raise RateError(f"project input {path} is not a .crk entry file or a folder with main.crk")
    return {"name": f"project-{index}-{source.stem}", "kind": "project", "requested_lines": None,
            "modules": None, "source": str(source), "expected_stdout": None, "known_files": None}


def measure_workload(workload, folder, settings):
    entry = {key: workload[key] for key in ("name", "kind", "requested_lines", "modules", "source")}
    entry["phases"] = {}
    state = {"sources": workload["known_files"]}

    def report_inputs(sources):
        resolved = sorted(str(Path(source).resolve()) for source in sources)
        if workload["known_files"] is not None and resolved != workload["known_files"]:
            raise RateError(f"{workload['name']}: the compiler read other files than were generated")
        if state["sources"] is not None and resolved != state["sources"]:
            raise RateError(f"{workload['name']}: the set of files read changed between samples")
        state["sources"] = resolved

    if state["sources"] is None and ("emit" not in settings["phases"] or not settings["allow_large"]):
        # A native build writes no dependency file, and the size of a project is not known
        # before the compiler has named its files: one untimed, bounded emission names them.
        out = folder / "discovery" / "out"
        result = measure_process(phase_command("emit", workload["source"], out), folder / "discovery", settings)
        if result["status"] != 0 or result["timed_out"]:
            raise _failure(result, folder / "discovery", f"{workload['name']} file discovery")
        report_inputs(validate_emit(out)[1])
        shutil.rmtree(out)
        entry["input_discovery"] = "one untimed emission before the samples"
        entry["inputs"] = source_metrics(state["sources"], tokens=settings["count_tokens"])
        if entry["inputs"]["physical_lines"] > LARGE_ABOVE and not settings["allow_large"]:
            entry["error"] = (f"{workload['name']} reads {entry['inputs']['physical_lines']} lines: "
                              f"more than {LARGE_ABOVE} needs --allow-large")
            return entry
    for phase in settings["phases"]:
        try:
            entry["phases"][phase] = run_phase(phase, workload, folder, settings, report_inputs)
        except RateError as error:
            entry["phases"][phase] = {"error": str(error)}
            entry["error"] = str(error)
            break
        if "inputs" not in entry:
            entry["inputs"] = source_metrics(state["sources"], tokens=settings["count_tokens"])
    if "inputs" in entry:
        for record in entry["phases"].values():
            if "error" not in record:
                record["summary"] = summarize(record["samples"], entry["inputs"])
    return entry


def default_address_space_base():
    """Darwin refuses an RLIMIT_AS smaller than the existing virtual mappings."""
    if sys.platform != "darwin":
        return 0
    # Query the driver before launching any samples. Running ps inside the
    # launcher would include it in the measured child resource usage.
    try:
        kib = int(subprocess.check_output(
            ["/bin/ps", "-o", "vsz=", "-p", str(os.getpid())], text=True, timeout=10))
        if kib <= 0:
            raise ValueError("nonpositive virtual size")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise RateError(f"cannot determine macOS virtual size: {error}") from error
    return kib * 1024


def measure(output, *, sizes=(), lines=None, modules=None, projects=(), phases=PHASES, samples=3,
            allow_large=False, timeout=600.0, run_timeout=60.0, memory_limit_mib=None, jobs=1, cpu=None,
            warmup=True, keep_artifacts=False, release=False, count_tokens=True):
    """Measure the selected workloads and write report.json under a new output folder."""
    output = Path(output).resolve()
    requested = [(name, SIZES[name], modules) for name in sizes]
    if lines is not None:
        requested.append((f"{lines}-lines", lines, modules))
    if not requested and not projects:
        raise RateError("select a generated size, --lines or a project input")
    large = [name for name, count, _ in requested if count > LARGE_ABOVE]
    if large and not allow_large:
        raise RateError(f"{', '.join(large)}: more than {LARGE_ABOVE} lines needs --allow-large")
    if samples < 1 or jobs < 1 or timeout <= 0 or (memory_limit_mib is not None and memory_limit_mib < 1):
        raise RateError("samples, jobs, timeout and memory limit must be positive")
    if not set(phases) <= set(PHASES) or not phases:
        raise RateError(f"phases are {', '.join(PHASES)}")
    if os.environ.get("UNI_COMPILER_PROFILE"):
        raise RateError("unset UNI_COMPILER_PROFILE: the profiler changes the time it measures")
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise RateError("the output folder must be new or empty; keep old evidence and choose another")
    workloads = [prepare_project(index, path) for index, path in enumerate(projects)]
    if os.name != "posix":
        raise RateError("timed runs require POSIX resource limits and process groups")
    if cpu is not None and (not hasattr(os, "sched_getaffinity") or cpu not in os.sched_getaffinity(0)):
        raise RateError("select an available CPU on a host with CPU affinity support")
    base = default_address_space_base() if memory_limit_mib is None else 0
    limit = base + (8192 if memory_limit_mib is None else memory_limit_mib) * 1024 * 1024
    environment = os.environ.copy()
    environment["UNI_NATIVE_JOBS"] = str(jobs)
    settings = {"phases": [phase for phase in PHASES if phase in phases], "samples": samples,
                "allow_large": allow_large, "timeout_seconds": timeout, "run_timeout_seconds": run_timeout,
                "address_space_bytes": limit, "address_space_base_bytes": base, "cpu": cpu, "release": release,
                "keep_artifacts": keep_artifacts, "count_tokens": count_tokens, "env": environment}
    output.mkdir(parents=True, exist_ok=True)
    report = {"format": FORMAT, "complete": False, "checkout": checkout(), "hardware": hardware(),
              "toolchain": toolchain(),
              "settings": {key: value for key, value in settings.items() if key != "env"} | {
                  "native_jobs": jobs, "warmup": warmup, "large_above_lines": LARGE_ABOVE,
                  "environment": {key: environment.get(key) for key in ENVIRONMENT}},
              "cache": {"compiler_process": "new for every sample",
                        "output_folder": "new for every sample, so .native-cache starts empty",
                        "native_objects_reused": "checked to be zero from .native-cache/build.json",
                        "check_cache": "not used: crank build does not read .crank-cache",
                        "python_bytecode": "the interpreter's own __pycache__, as counted before and after",
                        "python_bytecode_before": bytecode_state(),
                        "file_system": "not dropped; the warm-up reads the compiler and Clang once" if warmup
                                       else "not dropped"},
              "memory_method": "ru_maxrss of the measured process tree from RUSAGE_CHILDREN of a one-child "
                               "launcher: the largest single process, not a sum",
              "workloads": []}
    write_json(output / "report.json", report)
    if warmup:
        # Not a sample: a 40-line build is almost all start-up, kept as the fixed cost of a process.
        tiny = prepare_generated("warmup", 40, 2, output / "warmup")
        report["warmup"] = {}
        for phase in settings["phases"]:
            folder = output / "warmup" / phase
            result = measure_process(phase_command(phase, tiny["source"], folder / "out", release=release), folder, settings)
            if result["status"] != 0 or result["timed_out"]:
                raise _failure(result, folder, f"warm-up {phase}")
            shutil.rmtree(folder / "out")
            report["warmup"][phase] = result
    workloads = [prepare_generated(name, count, parts, output / f"generated-{name}")
                 for name, count, parts in requested] + workloads
    for workload in workloads:
        report["workloads"].append(measure_workload(workload, output / workload["name"], settings))
        write_json(output / "report.json", report)
    report["cache"]["python_bytecode_after"] = bytecode_state()
    report["hardware"]["load_average_at_end"] = list(os.getloadavg()) if hasattr(os, "getloadavg") else None
    report["complete"] = not any("error" in workload for workload in report["workloads"])
    write_json(output / "report.json", report)
    return report


def table(report):
    rows = ["workload phase files lines unique bytes tokens median_s lines/s tokens/s peak_rss_MiB valid"]
    for workload in report["workloads"]:
        inputs = workload.get("inputs", {})
        for phase, record in workload["phases"].items():
            summary = record.get("summary")
            counts = [inputs.get(name, "-") for name in ("files", "physical_lines", "unique_physical_lines", "bytes", "tokens")]
            if summary is None:
                rows.append(" ".join(map(str, [workload["name"], phase, *counts, "-", "-", "-", "-", "INVALID"])))
                continue
            rate = summary.get("tokens_per_second_median")
            rows.append(" ".join(map(str, [
                workload["name"], phase, *counts, f"{summary['median_seconds']:.3f}",
                f"{summary['physical_lines_per_second_median']:.0f}", "-" if rate is None else f"{rate:.0f}",
                f"{summary['peak_rss_kib'] / 1024:.1f}", "yes"])))
    return "\n".join(rows)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--output", type=Path, required=True, help="New or empty folder for report.json and logs")
    parser.add_argument("--size", nargs="+", choices=tuple(SIZES), default=[], help="Generated workload sizes in lines")
    parser.add_argument("--lines", type=int, help="One generated workload of this many lines")
    parser.add_argument("--modules", type=int, help="Modules per generated workload (default lines // 250)")
    parser.add_argument("--project", action="append", default=[], metavar="PATH",
                        help="A .crk entry file, or a folder with main.crk, measured as it is (repeatable)")
    parser.add_argument("--phases", nargs="+", choices=PHASES, default=list(PHASES))
    parser.add_argument("--samples", type=int, default=3, help="Fresh processes per phase (default 3)")
    parser.add_argument("--allow-large", action="store_true",
                        help=f"Permit inputs above {LARGE_ABOVE} lines; these take long and need much memory")
    parser.add_argument("--timeout", type=float, default=600.0, help="Seconds allowed to one compiler process")
    parser.add_argument("--run-timeout", type=float, default=60.0, help="Seconds allowed to one built program")
    parser.add_argument("--memory-limit-mib", type=int,
                        help="Absolute address-space limit in MiB (default 8192 plus initial mappings on macOS)")
    parser.add_argument("--jobs", type=int, default=1, help="UNI_NATIVE_JOBS for the native phase (default 1)")
    parser.add_argument("--cpu", type=int, help="Pin each measured process to this CPU")
    parser.add_argument("--release", action="store_true", help="Pass --release to the build")
    parser.add_argument("--no-warmup", action="store_true", help="Skip the untimed 40-line build of each phase")
    parser.add_argument("--no-tokens", action="store_true", help="Skip token counts")
    parser.add_argument("--keep-artifacts", action="store_true", help="Keep every sample's build folder")
    args = parser.parse_args(argv)
    try:
        report = measure(args.output, sizes=args.size, lines=args.lines, modules=args.modules, projects=args.project,
                         phases=args.phases, samples=args.samples, allow_large=args.allow_large, timeout=args.timeout,
                         run_timeout=args.run_timeout, memory_limit_mib=args.memory_limit_mib, jobs=args.jobs,
                         cpu=args.cpu, warmup=not args.no_warmup, keep_artifacts=args.keep_artifacts,
                         release=args.release, count_tokens=not args.no_tokens)
    except RateError as error:
        parser.exit(2, f"benchmark_compiler_rate: {error}\n")
    print(table(report))
    print(f"report: {args.output.resolve() / 'report.json'}")
    return 0 if report["complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
