"""Compare one-unit and cached-ThinLTO release builds on one program.

For each mode it times a clean release build, an unchanged rebuild and a
rebuild after a body-only text replacement in one module, then counts
the program's user-space instructions. Sources are copied into OUTPUT first, so
the checkout is never edited. One run per step: the numbers are a first look,
not a benchmark gate.

    python3 scripts/release_incremental_compare.py examples/compiler-workload/main.crk \
        examples/compiler-workload/parser.crk --replace OLD NEW -o SCRATCH/compare

A body-only edit keeps the common C header unchanged; an edit that adds or
changes a signature or layout rebuilds every module by design.
"""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
MODES = {"one-unit": ["--native-lto", "none"], "thin-cached": ["--native-lto", "thin"]}


def build(entry, output, mode):
    command = [sys.executable, str(ROOT / "crank"), "build", str(entry), "--target", "native",
               "--release", "--native-artifact", "exe", "-o", str(output), *MODES[mode]]
    start = time.perf_counter()
    subprocess.run(command, check=True, capture_output=True, text=True, timeout=600)
    return round(time.perf_counter() - start, 3)


def instructions(program, arguments):
    result = subprocess.run([sys.executable, str(ROOT / "crank_lang/tooling/native_instruction_profile.py"), "--json",
                             str(program), *arguments], check=True, capture_output=True, text=True,
                            timeout=600)
    return json.loads(result.stdout).get("instructions")


def thinlto_entries(output):
    directory = output / ".native-cache" / "thinlto"
    return sorted(p.name for p in directory.glob("llvmcache-*")) if directory.is_dir() else []


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("entry", help="program entry .crk file")
    parser.add_argument("edited", help="module file to edit; inside the entry's directory")
    parser.add_argument("-o", "--output", required=True, help="scratch directory, replaced")
    parser.add_argument("--replace", nargs=2, required=True, metavar=("OLD", "NEW"),
                        help="body-only edit: replace the single occurrence of OLD with NEW")
    parser.add_argument("--program-arg", action="append", default=[], help="argument for the program")
    args = parser.parse_args(argv)
    entry, edited = Path(args.entry).resolve(), Path(args.edited).resolve()
    sources = entry.parent
    if sources not in edited.parents:
        parser.error("the edited module must live under the entry's directory")
    output = Path(args.output).resolve()
    shutil.rmtree(output, ignore_errors=True)
    report = {}
    for mode in MODES:
        copy = output / mode / "src"
        shutil.copytree(sources, copy)
        build_dir = output / mode / "build"
        copied_entry, copied_edit = copy / entry.name, copy / edited.relative_to(sources)
        steps = {"clean": build(copied_entry, build_dir, mode)}
        steps["unchanged"] = build(copied_entry, build_dir, mode)
        before = set(thinlto_entries(build_dir))
        text = copied_edit.read_text()
        if text.count(args.replace[0]) != 1:
            parser.error("--replace OLD must occur exactly once in the edited module")
        copied_edit.write_text(text.replace(args.replace[0], args.replace[1]))
        steps["edited"] = build(copied_entry, build_dir, mode)
        row = {"seconds": steps, "instructions": instructions(build_dir / "program", args.program_arg)}
        if mode == "thin-cached":
            after = set(thinlto_entries(build_dir))
            row["thinlto_entries"] = len(after)
            row["thinlto_backends_after_edit"] = len(after - before)
        report[mode] = row
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
