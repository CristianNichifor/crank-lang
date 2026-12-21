#!/usr/bin/env python3
"""Compile the emitted C of example and benchmark programs with GCC.

Kernel phase K0 audit (docs/status/kernel-suitability.md): builds each program with
`crank build --target native`, keeps its module.c, compiles that file with GCC
at -O2 and -O3 under -std=c11 -Wall -Wextra and the kernel flags, runs the GCC
binaries and compares stdout and exit status with the Clang-built program.
Not part of required CI; exits 0 when gcc is absent.
"""
import argparse, collections, json, re, shutil, subprocess, sys, tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KERNEL_FLAGS = ["-fno-strict-aliasing", "-fno-strict-overflow", "-fno-delete-null-pointer-checks"]
LEVELS = ("-O2", "-O3")
# GCC reports union payloads built from compound literals as maybe
# uninitialized at -O3; only the tagged member is ever read.
WERROR_EXEMPT = ("-Wno-error=maybe-uninitialized",)
WARNING = re.compile(r"(?:warning|error): .*\[-W(?:error=)?([^\]=]+)\]")
CONSTRUCTS = {
    "__builtin_*": re.compile(r"__builtin_\w+"),
    "__attribute__": re.compile(r"__attribute__\s*\(\((\w+)"),
    "statement expression": re.compile(r"\(\{"),
    "typeof": re.compile(r"\b__typeof__\b|\btypeof\b"),
    "_Generic": re.compile(r"\b_Generic\b"),
    "#pragma clang": re.compile(r"#pragma\s+clang[^\n]*"),
    "__has_builtin/__has_attribute": re.compile(r"__has_(?:builtin|attribute)\b"),
    "__int128": re.compile(r"__int128"),
    "asm": re.compile(r"\b__asm__\b|\basm\s*\("),
}


def discover():
    found = []
    for base in ("examples", "benchmarks"):
        for path in sorted((ROOT / base).rglob("*.crk")):
            rel = path.relative_to(ROOT)
            if "invalid" in rel.parts:
                continue
            if re.search(r"^\s*(?:pub\s+)?fn\s+main\s*\(", path.read_text(), re.M):
                found.append(rel)
    return found


def run(command, **kwargs):
    return subprocess.run(command, capture_output=True, text=True, errors="replace", **kwargs)


def execute(binary, cwd, timeout):
    try:
        done = subprocess.run([str(binary)], cwd=cwd, stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=timeout)
        return {"exit": done.returncode, "stdout": done.stdout}
    except subprocess.TimeoutExpired:
        return {"exit": "timeout", "stdout": b""}


def constructs(source):
    found = {}
    for name, pattern in CONSTRUCTS.items():
        hits = collections.Counter(m.group(1) if pattern.groups else m.group(0)
                                   for m in pattern.finditer(source))
        if hits:
            found[name] = dict(hits)
    return found


def audit(program, gcc, work, timeout, werror=False):
    out = work / str(program).replace("/", "__")
    result = {"program": str(program)}
    built = run([sys.executable, str(ROOT / "crank"), "build", "--target", "native",
                 "--native-artifact", "exe", str(ROOT / program), "-o", str(out)], cwd=ROOT)
    executable = out / ("program.exe" if sys.platform == "win32" else "program")
    if built.returncode or not executable.exists():
        result["status"] = "uni-build-failed"
        result["detail"] = (built.stdout + built.stderr)[-400:]
        return result
    source = (out / "module.c").read_text()
    result["constructs"] = constructs(source)
    reference = execute(executable, ROOT / program.parent, timeout)
    result["clang_exit"] = reference["exit"]
    result["levels"] = {}
    for level in LEVELS:
        binary = out / f"gcc{level}{executable.suffix}"
        strict = ["-Werror", *WERROR_EXEMPT] if werror else []
        compiled = run([gcc, "-std=c11", level, "-Wall", "-Wextra", *strict, *KERNEL_FLAGS,
                        str(out / "module.c"), "-lm", "-o", str(binary)], cwd=out)
        warnings = collections.Counter("-W" + kind for kind in WARNING.findall(compiled.stderr))
        entry = {"warnings": dict(warnings)}
        if compiled.returncode:
            entry["status"] = "gcc-build-failed"
            entry["detail"] = compiled.stderr[-800:]
        else:
            got = execute(binary, ROOT / program.parent, timeout)
            same = got == reference
            entry["status"] = "same" if same else "differs"
            if not same:
                entry["detail"] = {"gcc_exit": got["exit"], "clang_exit": reference["exit"]}
        result["levels"][level] = entry
    statuses = {e["status"] for e in result["levels"].values()}
    result["status"] = "same" if statuses == {"same"} else ",".join(sorted(statuses - {"same"}))
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("programs", nargs="*", help="programs relative to the repo (default: all)")
    parser.add_argument("--gcc", default="gcc")
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--json", type=Path, help="write the full report here")
    parser.add_argument("--keep", type=Path, help="keep build directories here")
    parser.add_argument("--werror", action="store_true",
                        help="fail a program whose module.c raises any warning but maybe-uninitialized")
    args = parser.parse_args(argv)
    gcc = shutil.which(args.gcc)
    if not gcc:
        print(f"gcc_emitted_c: {args.gcc} not found; skipped")
        return 0
    version = run([gcc, "--version"]).stdout.splitlines()[0]
    programs = [Path(p) for p in args.programs] or discover()
    with tempfile.TemporaryDirectory(prefix="gcc-emitted-c-") as temp:
        work = args.keep or Path(temp)
        work.mkdir(parents=True, exist_ok=True)
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            results = list(pool.map(lambda p: audit(p, gcc, work, args.timeout, args.werror), programs))
    totals, kinds = collections.Counter(), collections.Counter()
    builtins = collections.Counter()
    for result in results:
        totals[result["status"]] += 1
        for entry in result.get("levels", {}).values():
            kinds.update(entry["warnings"])
        for name, hits in result.get("constructs", {}).items():
            for hit, count in hits.items():
                builtins[f"{name}: {hit}"] += count
        print(f"{result['status']:>18}  {result['program']}")
    strict = ["-Werror", *WERROR_EXEMPT] if args.werror else []
    report = {"gcc": version, "flags": ["-std=c11", "-Wall", "-Wextra", *strict, *KERNEL_FLAGS],
              "levels": list(LEVELS), "totals": dict(totals),
              "warnings_by_kind": dict(kinds.most_common()),
              "constructs": dict(builtins.most_common()), "results": results}
    print(json.dumps({k: report[k] for k in ("gcc", "totals", "warnings_by_kind", "constructs")}, indent=2))
    if args.json:
        args.json.write_text(json.dumps(report, indent=2, default=str) + "\n")
    return 0 if set(totals) <= {"same", "uni-build-failed"} else 1


if __name__ == "__main__":
    sys.exit(main())
