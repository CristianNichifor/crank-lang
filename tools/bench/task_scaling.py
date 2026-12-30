"""Bounded GitHub-hosted Linux measurements of the native task executor."""
import argparse
import json
import os
from pathlib import Path
import platform
from statistics import median
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "benchmarks/tasks-parallel.crk"
# Scopes, rounds per job, jobs per task. Keep the reference below 40M rounds.
CASES = {
    "tiny": (8192, 1, 1),
    "short": (4096, 64, 1),
    "medium": (1024, 512, 1),
    "long": (240, 4096, 1),
    "heavy": (64, 16384, 1),
    "coarse": (16, 125_000, 1),
    "batched": (128, 1, 64),
}
SHARED = {"fixed": "f", "adaptive": "a"}
UNEVEN = {"uneven-fixed": "u", "uneven-adaptive": "v", "uneven-bounded": "w"}
# Grain policy and the uneven case that measures it. Capped is the bounded case.
GRAIN_POLICIES = {"fixed": "uneven-fixed", "adaptive": "uneven-adaptive", "capped": "uneven-bounded"}
FIXED_GRAIN = 64
# Largest claim in the bounded case. It splits the leading heavy jobs into eight claims.
MAX_GRAIN = 128
# Leading jobs and their rounds in uneven_rounds of the benchmark. Others take one round.
HEAVY_JOBS, HEAVY_ROUNDS = 1024, 256
THREADS = (None, 1, 2, 4, 8)
REPEATS = 3
# Opt-in placement comparison (--placement). The spread cases run the same expensive
# jobs as the uneven cases, one at the start of every stride instead of all first.
SPREAD = {"spread-fixed": "x", "spread-adaptive": "y", "spread-bounded": "z"}
PLACEMENTS = ("prefix", "spread")
PLACEMENT_POLICIES = {"fixed": ("uneven-fixed", "spread-fixed"), "adaptive": ("uneven-adaptive", "spread-adaptive"),
                      "bounded": ("uneven-bounded", "spread-bounded")}
CAP_FUNCTIONS = {"uniform": "shared", "prefix": "shared_uneven", "spread": "shared_spread"}
CAPS = (None, 64, 128, 256)
CAP_CASES = {(placement, cap): chr(ord('A') + len(CAPS) * i + j)
             for i, placement in enumerate(CAP_FUNCTIONS) for j, cap in enumerate(CAPS)}
# Added only to the opt-in comparisons, so the default binaries keep their source.
SPREAD_SOURCE = """// One expensive job starts every STRIDE jobs, so claims of one size get equal work.
fn spread_rounds(index: i64) -> i64 {
    if index % STRIDE == 0 { return ROUNDS }
    return 1
}

fn drain_spread(jobs: ref work.Batch) -> i64 {
    mut total: i64 = 0
    while true {
        let range = work.claim(ref jobs)
        if range.start == range.end { break }
        for index in range.start..range.end {
            total += mix((index as i64) + 1, spread_rounds(index as i64))
        }
    }
    return total
}

fn shared_spread(executor: task.Executor, jobs: ref work.Batch) -> Error!i64 {
    mut total: i64 = 0
    try task_scope tasks = task.scope(executor, task.Policy.join_all) {
        let a = try spawn tasks, drain_spread(ref jobs)
        let b = try spawn tasks, drain_spread(ref jobs)
        let c = try spawn tasks, drain_spread(ref jobs)
        let d = try spawn tasks, drain_spread(ref jobs)
        let e = try spawn tasks, drain_spread(ref jobs)
        let f = try spawn tasks, drain_spread(ref jobs)
        let g = try spawn tasks, drain_spread(ref jobs)
        let h = try spawn tasks, drain_spread(ref jobs)
        total = try task.join(move a) + try task.join(move b) + try task.join(move c) + try task.join(move d)
        total += try task.join(move e) + try task.join(move f) + try task.join(move g) + try task.join(move h)
    }
    return total
}

"""
CRANK = [sys.executable, str(ROOT / "crank")]


def hosted():
    env = os.environ
    return (sys.platform == "linux" and env.get("GITHUB_ACTIONS") == "true"
            and env.get("RUNNER_OS") == "Linux"
            and env.get("RUNNER_ENVIRONMENT", env.get("CRANK_TASK_RUNNER")) == "github-hosted")


def cpu_model(cpuinfo):
    fields = {}
    for line in cpuinfo.splitlines():
        key, _, value = line.partition(":")
        fields.setdefault(key.strip(), value.strip())
    arm = " ".join(f"{key} {fields[key]}" for key in ("CPU implementer", "CPU part", "CPU revision")
                   if key in fields)
    return fields.get("model name") or arm or fields.get("Hardware") or platform.processor() or "unknown"


def runner():
    model = cpu_model(Path("/proc/cpuinfo").read_text())
    return {"cpu_model": model, "logical_cpus": os.cpu_count(), "available_cpus": len(os.sched_getaffinity(0)),
            "architecture": platform.machine(), "kernel": platform.release(),
            "revision": os.getenv("GITHUB_SHA"), "image": os.getenv("ImageVersion")}


def checksum(jobs):
    total = 0
    for seed, rounds in jobs:
        value = seed
        acc = 0
        for _ in range(rounds):
            value = value * 48271 % 2147483647
            acc += value ^ (value >> 7)
        total += acc % 1000000007
    return f"{total}\n".encode()


def reference(scopes, rounds):
    return checksum((seed, rounds) for seed in range(1, scopes * 8 + 1))


def uneven_reference(count):
    return checksum((index + 1, HEAVY_ROUNDS if index < HEAVY_JOBS else 1) for index in range(count))


def uneven_total(count):
    heavy = min(count, HEAVY_JOBS)
    return heavy * HEAVY_ROUNDS + count - heavy


def spread_stride(count):
    heavy = min(count, HEAVY_JOBS)
    if count < 1 or count % heavy:
        raise ValueError(f"{count} jobs cannot space {HEAVY_JOBS} expensive jobs evenly")
    return count // heavy


def spread_reference(count):
    stride = spread_stride(count)
    return checksum((index + 1, HEAVY_ROUNDS if index % stride == 0 else 1) for index in range(count))


def largest_claim(spread, grain, count):
    """Rounds in the first claim, which no later claim exceeds in either placement."""
    size = min(grain, count)
    heavy = -(-size // spread_stride(count)) if spread else min(size, HEAVY_JOBS)
    return heavy * HEAVY_ROUNDS + size - heavy


def heavy_claims(spread, grain, count):
    heavy = min(count, HEAVY_JOBS)
    if not spread:
        return -(-heavy // grain)
    stride = spread_stride(count)
    return len({index * stride // grain for index in range(heavy)})


def expected_grain(name, count, threads):
    if name.endswith("fixed"):
        return FIXED_GRAIN
    adaptive = 1 + (count - 1) // (4 * (threads or 1))
    return min(adaptive, MAX_GRAIN) if name.endswith("bounded") else adaptive


def program(threads, placement=False, *, cap_sweep=False):
    # Reuse the entire benchmark up to its standalone entry point. One build
    # per executor setting keeps the matrix independent of the number of cases.
    body, marker, _ = SOURCE.read_text().partition("fn main(")
    if not marker:
        raise ValueError(f"{SOURCE} has no main")
    if placement or cap_sweep:
        stride = spread_stride(CASES["tiny"][0] * 8)
        body += SPREAD_SOURCE.replace("STRIDE", str(stride)).replace("ROUNDS", str(HEAVY_ROUNDS))
    executor = "task.parallel(host)" if threads else "task.sequential()"
    lines = ["fn main(host: Host) -> Error!void {",
             "    mut heap = system_allocator()",
             "    let args = os.args(host, mut heap) catch fail Error.Usage",
             "    if args.len != 2 or args[1] != 0 { fail Error.Usage }",
             f"    let executor = {executor}",
             "    match args[0] {"]
    for index, (scopes, rounds, batch) in enumerate(CASES.values()):
        lines.append(f"        '{index}' {{ print(try workload(executor, {scopes}, {rounds}, {batch})) }}")
    count = CASES["tiny"][0] * 8

    def arm(selector, function, fixed, cap):
        if fixed:
            grain, plan = str(FIXED_GRAIN), f"work.batch({count}, {FIXED_GRAIN})"
        else:
            kind = "bounded" if cap is not None else "adaptive"
            sizing = f"{count}, {threads or 1}" + (f", {cap}" if cap is not None else "")
            grain, plan = f"work.{kind}_grain({sizing})", f"work.{kind}_batch({sizing})"
        lines.extend([f"        '{selector}' {{", f"            let jobs = try {plan}",
                      f"            print({grain})", f"            print(try {function}(executor, ref jobs))",
                      "        }"])

    if cap_sweep:
        for (placement_name, cap), selector in CAP_CASES.items():
            arm(selector, CAP_FUNCTIONS[placement_name], False, cap)
    else:
        for name, selector in (SHARED | UNEVEN | (SPREAD if placement else {})).items():
            function = "shared_spread" if name in SPREAD else "shared_uneven" if name in UNEVEN else "shared"
            arm(selector, function, name.endswith("fixed"), MAX_GRAIN if name.endswith("bounded") else None)
    lines += ["        _ { fail Error.Usage }", "    }", "}", ""]
    return body + "\n".join(lines)


def invoke(command, deadline, limit):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("task scaling budget exhausted")
    return subprocess.run(command, cwd=ROOT, timeout=min(remaining, limit), check=True,
                          stdout=subprocess.PIPE).stdout


def build(folder, deadline, placement=False, *, cap_sweep=False):
    binaries = {}
    eligible = {}
    for threads in THREADS:
        source = folder / f"case-{threads or 'control'}.crk"
        source.write_text(program(threads, cap_sweep=True) if cap_sweep else
                          program(threads, True) if placement else program(threads))
        if threads == 1:
            tasks = json.loads(invoke([*CRANK, "effects", source], deadline, 30))["tasks"]
            for function in ("fan", "shared", "shared_uneven", *(("shared_spread",) if placement or cap_sweep else ())):
                sites = [task for task in tasks if task["function"] == function]
                if len(sites) != 8:
                    raise ValueError(f"expected eight task sites in {function}, got {len(sites)}")
                eligible[function] = sum(site["runs"] == "pool" for site in sites)
        destination = folder / f"native-{threads or 'control'}"
        flags = ["--threads", str(threads)] if threads else []
        invoke([*CRANK, "build", source, "--target", "native", "--release", *flags, "-o", destination],
               deadline, 90)
        binaries[threads] = destination / "program"
    return binaries, eligible


def child_cpu_ns():
    # The hosted driver waits for one child at a time. Sample outside the
    # wall clock interval, after the previous invocation has been reaped.
    if sys.platform != "linux":
        return None
    import resource
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return round((usage.ru_utime + usage.ru_stime) * 1e9)


def measure(binaries, selector, expected, scopes, deadline, grains=None, *, repeats=REPEATS):
    cases = {selector: (expected, grains)}
    return measure_cases(binaries, cases, scopes, deadline, repeats)[selector]


def measure_cases(binaries, cases, scopes, deadline, repeats):
    """Interleave policies on each executor, preserving the same round index for ratios."""
    selectors = list(cases)
    samples = {key: {n: [] for n in THREADS} for key in selectors}
    cpu = {key: {n: [] for n in THREADS} for key in selectors}
    # Forty rounds balance all 5 executor positions and all 4 policy positions.
    for turn in range(repeats + 1):
        offset = turn % len(THREADS)
        first = turn % len(selectors)
        for n in THREADS[offset:] + THREADS[:offset]:
            for selector in selectors[first:] + selectors[:first]:
                expected, grains = cases[selector]
                before = child_cpu_ns()
                start = time.perf_counter_ns()
                output = invoke([binaries[n], selector], deadline, 15)
                elapsed = time.perf_counter_ns() - start
                wanted = expected if grains is None else f"{grains[n]}\n".encode() + expected
                if output != wanted:
                    raise ValueError(f"{binaries[n]} case {selector} expected {wanted!r}, got {output[:128]!r}")
                if turn:
                    samples[selector][n].append(elapsed)
                    if before is not None:
                        cpu[selector][n].append(child_cpu_ns() - before)
    return {key: timing_rows(samples[key], cpu[key], scopes, repeats, grains)
            for key, (_, grains) in cases.items()}


def timing_rows(samples, cpu, scopes, repeats, grains):
    baseline = median(samples[1])
    rows = []
    for n, times in samples.items():
        duration = median(times)
        speedup = baseline / duration
        rows.append({"executor": "parallel" if n else "sequential", "threads": n,
                     "samples_ns": times, "median_ns": duration, "ns_per_scope": duration / scopes,
                     "speedup_vs_one": speedup, "efficiency": speedup / n if n else None})
        if repeats >= 40:
            # Nearest rank, using the same wall times as the median.
            rows[-1]["p95_ns"] = sorted(times)[(95 * repeats + 99) // 100 - 1]
        if cpu[n]:
            rows[-1].update(cpu_samples_ns=cpu[n], median_cpu_ns=median(cpu[n]),
                            cpu_per_wall=median(c / t for c, t in zip(cpu[n], times, strict=True)))
        if grains is not None:
            rows[-1]["grain"] = grains[n]
    return rows


def comparisons(cases):
    # Walk back from coarse so a noisy, isolated win cannot set the crossover.
    single = sorted((case for case in cases.values() if case["jobs_per_task"] == 1),
                    key=lambda case: case["rounds_per_task"], reverse=True)
    crossover = {}
    for n in THREADS[2:]:
        first = None
        for case in single:
            row = next(row for row in case["rows"] if row["threads"] == n)
            if row["speedup_vs_one"] <= 1:
                break
            first = case["rounds_per_task"]
        crossover[str(n)] = first

    for field in ("jobs", "rounds_per_job", "verified_sum"):
        if any(cases["tiny"][field] != cases[name][field] for name in ("batched", *SHARED)):
            raise ValueError(f"batch comparison differs in {field}")
    for field in ("jobs", "total_rounds", "verified_sum"):
        if any(cases["uneven-fixed"][field] != cases[name][field] for name in UNEVEN):
            raise ValueError(f"uneven comparison differs in {field}")

    def ratios(base, candidate):
        before = {row["threads"]: row["median_ns"] for row in cases[base]["rows"]}
        return {str(row["threads"] or "sequential"): before[row["threads"]] / row["median_ns"]
                for row in cases[candidate]["rows"]}

    return {"crossover_rounds": crossover, "batch_speedup": ratios("tiny", "batched"),
            "adaptive_speedup": ratios("fixed", "adaptive"),
            "uneven_adaptive_speedup": ratios("uneven-fixed", "uneven-adaptive"),
            "uneven_bounded_speedup": ratios("uneven-adaptive", "uneven-bounded")}


def grain_comparison(cases):
    """Fixed, adaptive and capped grain on the same uneven work, one entry per executor.

    Derived from the measured uneven cases only. Every entry compares the three
    policies at one thread count, so the drain tasks and pool sites are matched.
    """
    chosen = {policy: cases[name] for policy, name in GRAIN_POLICIES.items()}
    base = chosen["fixed"]
    for field in ("jobs", "total_rounds", "verified_sum", "scopes", "tasks_per_scope", "pool_eligible_sites"):
        if any(case[field] != base[field] for case in chosen.values()):
            raise ValueError(f"grain comparison differs in {field}")
    order = [row["threads"] for row in base["rows"]]
    if len(set(order)) != len(order) or any([row["threads"] for row in case["rows"]] != order
                                            for case in chosen.values()):
        raise ValueError("grain comparison differs in threads")
    jobs, total, scopes = base["jobs"], base["total_rounds"], base["scopes"]
    entries = []
    for index, threads in enumerate(order):
        policies = {}
        for policy, case in chosen.items():
            row = case["rows"][index]
            grain, duration = row["grain"], row["median_ns"]
            if grain < 1:
                raise ValueError(f"grain comparison has grain {grain} in {GRAIN_POLICIES[policy]}")
            claims = -(-jobs // grain)
            largest = uneven_total(min(grain, jobs))
            policies[policy] = {
                "grain": grain, "claims": claims, "heavy_claims": -(-min(HEAVY_JOBS, jobs) // grain),
                "largest_claim_rounds": largest, "largest_claim_share": largest / total,
                "median_ns": duration, "ns_per_scope": duration / scopes,
                "ns_per_claim": duration / (scopes * claims), "ns_per_job": duration / (scopes * jobs),
                "ns_per_round": duration / (scopes * total),
                "speedup_vs_one": row.get("speedup_vs_one"),
            }
        fixed = policies["fixed"]["median_ns"]
        for values in policies.values():
            values["speedup_vs_fixed"] = fixed / values["median_ns"]
        entries.append({"executor": "parallel" if threads else "sequential", "threads": threads,
                        "lowest_median": min(policies, key=lambda policy: policies[policy]["median_ns"]),
                        "policies": policies})
    return {"cases": dict(GRAIN_POLICIES), "jobs": jobs, "total_rounds": total, "scopes": scopes,
            "participants": base["tasks_per_scope"], "pool_eligible_sites": base["pool_eligible_sites"],
            "heavy_jobs": min(HEAVY_JOBS, jobs), "heavy_rounds": HEAVY_ROUNDS,
            "fixed_grain": FIXED_GRAIN, "max_grain": MAX_GRAIN, "rows": entries}


def collect():
    deadline = time.monotonic() + 480
    result = {"runner": runner(), "warmups": 1, "repeats": REPEATS, "cases": {}}
    with tempfile.TemporaryDirectory(prefix="task-scaling-") as folder:
        binaries, pooled = build(Path(folder), deadline)
        for index, (name, (scopes, rounds, batch)) in enumerate(CASES.items()):
            expected = reference(scopes * batch, rounds)
            rows = measure(binaries, str(index), expected, scopes, deadline)
            result["cases"][name] = {
                "scopes": scopes, "tasks_per_scope": 8, "rounds_per_task": rounds * batch,
                "jobs": scopes * batch * 8, "jobs_per_task": batch, "rounds_per_job": rounds,
                "pool_eligible_sites": pooled["fan"], "verified_sum": int(expected), "rows": rows,
            }
        tiny = result["cases"]["tiny"]
        count = tiny["jobs"]
        uniform = f"{tiny['verified_sum']}\n".encode()
        weighted = uneven_reference(count)
        for name, selector in (SHARED | UNEVEN).items():
            uneven = name in UNEVEN
            expected = weighted if uneven else uniform
            grains = {n: expected_grain(name, count, n) for n in THREADS}
            rows = measure(binaries, selector, expected, 1, deadline, grains)
            result["cases"][name] = {
                "scopes": 1, "tasks_per_scope": 8, "rounds_per_task": None,
                "jobs": count, "jobs_per_task": None, "rounds_per_job": None if uneven else 1,
                "total_rounds": uneven_total(count) if uneven else count,
                "pool_eligible_sites": pooled["shared_uneven" if uneven else "shared"],
                "verified_sum": int(expected), "rows": rows,
            }
    result.update(comparisons(result["cases"]))
    result["uneven_grain"] = grain_comparison(result["cases"])
    return result


def placement_comparison(cases):
    """Expensive jobs first versus evenly spaced, per grain policy and executor.

    Both placements run the same jobs and rounds from the same binaries. Their
    sums differ because other seeds get the expensive rounds.
    """
    chosen = {policy: dict(zip(PLACEMENTS, (cases[prefix], cases[spread])))
              for policy, (prefix, spread) in PLACEMENT_POLICIES.items()}
    every = [case for pair in chosen.values() for case in pair.values()]
    base = every[0]
    for field in ("jobs", "total_rounds", "heavy_jobs", "scopes", "tasks_per_scope"):
        if any(case[field] != base[field] for case in every):
            raise ValueError(f"placement comparison differs in {field}")
    groups = {placement: [pair[placement] for pair in chosen.values()] for placement in PLACEMENTS}
    for placement, group in groups.items():
        if any(case["placement"] != placement for case in group):
            raise ValueError(f"placement comparison expected {placement} cases")
        for field in ("verified_sum", "pool_eligible_sites"):
            if any(case[field] != group[0][field] for case in group):
                raise ValueError(f"placement comparison differs in {field} for {placement}")
    sums = {placement: group[0]["verified_sum"] for placement, group in groups.items()}
    if sums["prefix"] == sums["spread"]:
        raise ValueError("placement comparison has one sum for both placements")
    order = [row["threads"] for row in base["rows"]]
    if len(set(order)) != len(order) or any([row["threads"] for row in case["rows"]] != order for case in every):
        raise ValueError("placement comparison differs in threads")
    jobs, total, scopes = base["jobs"], base["total_rounds"], base["scopes"]
    entries = []
    for index, threads in enumerate(order):
        policies = {}
        for policy, pair in chosen.items():
            rows = {placement: case["rows"][index] for placement, case in pair.items()}
            grain = rows["prefix"]["grain"]
            if grain < 1 or rows["spread"]["grain"] != grain:
                raise ValueError(f"placement comparison differs in grain for {policy}")
            values = {"grain": grain, "claims": -(-jobs // grain)}
            for placement, row in rows.items():
                spread = placement == "spread"
                largest, duration = largest_claim(spread, grain, jobs), row["median_ns"]
                values[placement] = {
                    "heavy_claims": heavy_claims(spread, grain, jobs), "largest_claim_rounds": largest,
                    "largest_claim_share": largest / total, "median_ns": duration,
                    "ns_per_scope": duration / scopes, "ns_per_round": duration / (scopes * total),
                    "speedup_vs_one": row.get("speedup_vs_one"),
                }
            values["spread_speedup"] = values["prefix"]["median_ns"] / values["spread"]["median_ns"]
            policies[policy] = values
        lowest = {placement: min(policies, key=lambda policy: policies[policy][placement]["median_ns"])
                  for placement in PLACEMENTS}
        entries.append({"executor": "parallel" if threads else "sequential", "threads": threads,
                        "lowest_median": lowest, "policies": policies})
    return {"cases": {policy: dict(zip(PLACEMENTS, names)) for policy, names in PLACEMENT_POLICIES.items()},
            "jobs": jobs, "total_rounds": total, "scopes": scopes, "participants": base["tasks_per_scope"],
            "heavy_jobs": base["heavy_jobs"], "heavy_rounds": HEAVY_ROUNDS, "stride": spread_stride(jobs),
            "fixed_grain": FIXED_GRAIN, "max_grain": MAX_GRAIN, "verified_sum": sums,
            "pool_eligible_sites": {placement: group[0]["pool_eligible_sites"] for placement, group in groups.items()},
            "rows": entries}


def collect_placement(**timing):
    """Measure only the uneven and spread cases, each pair back to back from the same binaries."""
    count = CASES["tiny"][0] * 8
    expected = {"prefix": uneven_reference(count), "spread": spread_reference(count)}
    selectors = UNEVEN | SPREAD
    repeats = timing.get("repeats", REPEATS)
    deadline = time.monotonic() + 480
    result = {"runner": runner(), "warmups": 1, "repeats": repeats, "cases": {}}
    with tempfile.TemporaryDirectory(prefix="task-placement-") as folder:
        binaries, pooled = build(Path(folder), deadline, placement=True)
        for names in PLACEMENT_POLICIES.values():
            for placement, name in zip(PLACEMENTS, names):
                grains = {n: expected_grain(name, count, n) for n in THREADS}
                rows = measure(binaries, selectors[name], expected[placement], 1, deadline, grains, **timing)
                result["cases"][name] = {
                    "placement": placement, "scopes": 1, "tasks_per_scope": 8, "jobs": count,
                    "heavy_jobs": min(count, HEAVY_JOBS), "total_rounds": uneven_total(count),
                    "pool_eligible_sites": pooled["shared_spread" if placement == "spread" else "shared_uneven"],
                    "verified_sum": int(expected[placement]), "rows": rows,
                }
    result["placement"] = placement_comparison(result["cases"])
    return result


def collect_cap_sweep():
    """Five builds and 2,460 executions per host including warmups, within the usual eight minutes."""
    deadline = time.monotonic() + 480
    count = CASES["tiny"][0] * 8
    expected = {"uniform": reference(count // 8, 1), "prefix": uneven_reference(count),
                "spread": spread_reference(count)}
    if len(set(expected.values())) != len(CAP_FUNCTIONS):
        raise ValueError("cap sweep needs distinct checksums for all three job layouts")
    repeats = 40
    cases = {}
    report = {"runner": runner(), "warmups": 1, "repeats": repeats, "cases": cases,
              "cap_sweep": {"jobs": count, "maxima": list(CAPS), "stride": spread_stride(count),
                            "heavy_jobs": min(count, HEAVY_JOBS), "heavy_rounds": HEAVY_ROUNDS}}
    with tempfile.TemporaryDirectory(prefix="task-caps-") as folder:
        binaries, pooled = build(Path(folder), deadline, cap_sweep=True)
        adaptive = {n: expected_grain("adaptive", count, n) for n in THREADS}
        for placement, function in CAP_FUNCTIONS.items():
            plans = {}
            for cap in CAPS:
                grains = adaptive if cap is None else {n: min(g, cap) for n, g in adaptive.items()}
                plans[CAP_CASES[placement, cap]] = expected[placement], grains
            measured = measure_cases(binaries, plans, 1, deadline, repeats)
            baseline = measured[CAP_CASES[placement, None]]
            uniform = placement == "uniform"
            total = count if uniform else uneven_total(count)
            for cap in CAPS:
                policy = "adaptive" if cap is None else f"cap-{cap}"
                rows = measured[CAP_CASES[placement, cap]]
                for row, control in zip(rows, baseline, strict=True):
                    grain = row["grain"]
                    largest = grain if uniform else largest_claim(placement == "spread", grain, count)
                    ratios = [a / b for a, b in zip(control["samples_ns"], row["samples_ns"], strict=True)]
                    row.update(claims=-(-count // grain), largest_claim_rounds=largest,
                               largest_claim_share=largest / total, paired_speedup_vs_adaptive=median(ratios),
                               faster_than_adaptive=sum(value > 1 for value in ratios))
                cases[f"{placement}-{policy}"] = {
                    "placement": placement, "maximum": cap, "scopes": 1, "tasks_per_scope": 8,
                    "jobs": count, "total_rounds": total, "pool_eligible_sites": pooled[function],
                    "verified_sum": int(expected[placement]), "rows": rows,
                }
    return report


def cap_summary(report):
    host, sweep = report["runner"], report["cap_sweep"]
    lines = ["## Native task scaling, adaptive grain caps", "",
             f"{host['cpu_model']} · {host['available_cpus']} available of {host['logical_cpus']} logical CPUs", "",
             f"{sweep['jobs']:,} jobs per scope. Uniform uses one round per job. Prefix and spread give "
             f"{sweep['heavy_jobs']:,} jobs {sweep['heavy_rounds']} rounds each, first or every "
             f"{sweep['stride']} jobs. Claims count nonempty ranges. Largest is one claim's share of rounds. "
             "A worker can take several claims.", "",
             f"One warmup and {report['repeats']} timed processes per row. Policy order rotates each round. "
             "Paired speedup is the median of adaptive time divided by policy time in the same round. "
             "Above 1 favors the cap. Wins count strictly faster rounds. "
             "Speedup vs 1T divides the same policy's one-participant median by this row's median.", "",
             "| Case | Executor | Grain | Claims | Largest | Median ms | P95 ms | Paired speedup | Wins | Speedup vs 1T |",
             "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for name, case in report["cases"].items():
        for row in case["rows"]:
            label = f"parallel {row['threads']}" if row["threads"] else "sequential"
            wins = row["faster_than_adaptive"] if case["maximum"] is not None else "—"
            lines.append(f"| {name} | {label} | {row['grain']:,} | {row['claims']:,} | "
                         f"{row['largest_claim_share']:.2%} | {row['median_ns'] / 1e6:.3f} | "
                         f"{row['p95_ns'] / 1e6:.3f} | {row['paired_speedup_vs_adaptive']:.2f}× | {wins} | "
                         f"{row['speedup_vs_one']:.2f}× |")
    return "\n".join(lines + process_summary(report)) + "\n"


def process_summary(report):
    """Keep earlier reports without process CPU samples readable."""
    rows = [(name, row) for name, case in report.get("cases", {}).items() for row in case["rows"]]
    if not rows or any("median_cpu_ns" not in row for _, row in rows):
        return []
    lines = ["", "### Whole-process CPU and wall time", "",
             f"{report['repeats']} timed invocations per row. CPU includes user and system time across threads. "
             "CPU / wall is the median of individual ratios. P95 requires at least 40 samples.", "",
             "| Work | Executor | Median wall ms | P95 wall ms | Median CPU ms | CPU / wall |",
             "| --- | --- | ---: | ---: | ---: | ---: |"]
    for name, row in rows:
        label = f"parallel {row['threads']}" if row["threads"] else "sequential"
        p95 = f"{row['p95_ns'] / 1e6:.3f}" if "p95_ns" in row else "—"
        lines.append(f"| {name} | {label} | {row['median_ns'] / 1e6:.3f} | {p95} | "
                     f"{row['median_cpu_ns'] / 1e6:.3f} | {row['cpu_per_wall']:.2f} |")
    return lines


def placement_summary(report):
    host, placed = report["runner"], report["placement"]
    sites = placed["pool_eligible_sites"]
    lines = ["## Native task scaling, expensive job placement", "",
             f"{host['cpu_model']} · {host['available_cpus']} available of {host['logical_cpus']} logical CPUs", "",
             f"Both placements run {placed['jobs']:,} jobs and {placed['total_rounds']:,} rounds with "
             f"{placed['participants']} drain tasks. {placed['heavy_jobs']:,} jobs take {placed['heavy_rounds']:,} "
             f"rounds each. Prefix runs them first ({sites['prefix']} pool-eligible sites). Spread starts one "
             f"every {placed['stride']:,} jobs ({sites['spread']} pool-eligible sites). Largest claim is its share "
             "of all rounds. The ratio divides the prefix median by the spread median.", "",
             "| Executor | Policy | Grain | Claims | Prefix largest claim | Spread largest claim | Prefix ms "
             "| Spread ms | Prefix ÷ spread |",
             "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for entry in placed["rows"]:
        label = f"parallel {entry['threads']}" if entry["threads"] else "sequential"
        for policy, values in entry["policies"].items():
            prefix, spread = values["prefix"], values["spread"]
            lines.append(f"| {label} | {policy} | {values['grain']:,} | {values['claims']:,} | "
                         f"{prefix['largest_claim_share']:.1%} | {spread['largest_claim_share']:.1%} | "
                         f"{prefix['ns_per_scope'] / 1e6:.3f} | {spread['ns_per_scope'] / 1e6:.3f} | "
                         f"{values['spread_speedup']:.2f}× |")
    lines += ["", "### Policy with the lowest median", ""]
    for entry in placed["rows"]:
        label = f"parallel {entry['threads']}" if entry["threads"] else "sequential"
        lowest = entry["lowest_median"]
        lines.append(f"- {label} — prefix {lowest['prefix']}, spread {lowest['spread']}")
    return "\n".join(lines + process_summary(report)) + "\n"


def summary(report):
    host = report["runner"]
    lines = ["## Native task scaling", "",
             f"{host['cpu_model']} · {host['available_cpus']} available of {host['logical_cpus']} logical CPUs",
             "", "End-to-end medians include startup and teardown. Speedup uses parallel with one thread.",
             "", "| Work | Pool eligible | Executor | Median ms | ns/scope | Speedup | Efficiency |",
             "| --- | ---: | --- | ---: | ---: | ---: | ---: |"]
    for name, case in report["cases"].items():
        for row in case["rows"]:
            work = (f"{name} (grain {row['grain']:,})" if "grain" in row
                    else f"{name} ({case['rounds_per_task']:,} rounds)")
            label = f"parallel {row['threads']}" if row["threads"] else "sequential"
            efficiency = f"{row['efficiency']:.1%}" if row["threads"] else "—"
            eligible = f"{case['pool_eligible_sites']}/8" if row["threads"] else "—"
            lines.append(f"| {work} | {eligible} | {label} | {row['median_ns'] / 1e6:.3f} | "
                         f"{row['ns_per_scope']:.1f} | {row['speedup_vs_one']:.2f}× | {efficiency} |")
    lines += ["", "### First sampled win sustained through coarser tasks", "",
              "Each row compares against one thread. Units are rounds per unbatched task.", ""]
    for n, rounds in report["crossover_rounds"].items():
        lines.append(f"- {n} threads — {rounds if rounds is not None else 'no sustained win'}")
    batch = report["cases"]["batched"]
    lines += ["", f"### Tiny jobs batched {batch['jobs_per_task']} per task", "",
              f"Same {batch['jobs']:,} jobs. Ratios divide the unbatched median by the batched median.", ""]
    for label, ratio in report["batch_speedup"].items():
        executor = label if label == "sequential" else f"parallel {label}"
        lines.append(f"- {executor} — {ratio:.2f}×")
    uneven = report["cases"]["uneven-fixed"]
    for title, note, key in (
            ("Shared batch", "", "adaptive_speedup"),
            ("Uneven shared batch",
             f" Both run the same {uneven['jobs']:,} jobs and {uneven['total_rounds']:,} rounds,"
             " with the expensive jobs first.", "uneven_adaptive_speedup")):
        lines += ["", f"### {title}, fixed grain 64 versus experimental adaptive grain", "",
                  f"Each ratio divides the fixed median by the adaptive median for one scope.{note}", ""]
        for label, ratio in report[key].items():
            executor = label if label == "sequential" else f"parallel {label}"
            lines.append(f"- {executor} — {ratio:.2f}×")
    lines += ["", f"### Uneven shared batch, adaptive grain versus a maximum of {MAX_GRAIN}", "",
              "Each ratio divides the adaptive median by the bounded median for the same uneven work.", ""]
    for label, ratio in report["uneven_bounded_speedup"].items():
        executor = label if label == "sequential" else f"parallel {label}"
        lines.append(f"- {executor} — {ratio:.2f}×")
    grain = report.get("uneven_grain")  # Absent from reports written before this comparison.
    if grain:
        lines += ["", "### Uneven shared batch, grain policies side by side", "",
                  f"Each executor runs the same {grain['jobs']:,} jobs and {grain['total_rounds']:,} rounds with "
                  f"{grain['participants']} drain tasks, {grain['pool_eligible_sites']} of them pool eligible. "
                  "Largest claim is its share of all rounds. The ratio divides the fixed median by the row's median.",
                  "", "| Executor | Policy | Grain | Claims | Largest claim | ms/scope | ns/round | vs fixed |",
                  "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
        for entry in grain["rows"]:
            label = f"parallel {entry['threads']}" if entry["threads"] else "sequential"
            for policy, values in entry["policies"].items():
                lines.append(f"| {label} | {policy} | {values['grain']:,} | {values['claims']:,} | "
                             f"{values['largest_claim_share']:.1%} | {values['ns_per_scope'] / 1e6:.3f} | "
                             f"{values['ns_per_round']:.1f} | {values['speedup_vs_fixed']:.2f}× |")
    return "\n".join(lines + process_summary(report)) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--summary", type=Path, required=True)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--placement", action="store_true",
                       help="measure only expensive jobs first versus evenly spaced, in place of the sweep")
    modes.add_argument("--cap-sweep", action="store_true",
                       help="compare adaptive with caps 64, 128 and 256 across three job layouts, 40 samples per row")
    parser.add_argument("--placement-repeats", type=int, choices=(3, 40),
                        help="timed invocations per placement row, use 40 for p95")
    args = parser.parse_args(argv)
    if args.placement_repeats is not None and not args.placement:
        parser.error("--placement-repeats requires --placement")
    if not hosted():
        parser.error("requires a GitHub-hosted Linux runner")
    timing = {} if args.placement_repeats is None else {"repeats": args.placement_repeats}
    if args.cap_sweep:
        report, render = collect_cap_sweep(), cap_summary
    elif args.placement:
        report, render = collect_placement(**timing), placement_summary
    else:
        report, render = collect(), summary
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    with args.summary.open("a", encoding="utf-8") as file:
        file.write(render(report))


if __name__ == "__main__":
    main()
