"""Shared driver of the review generators: run a program, compare the backends.

Nothing here knows a machine path. Programs are written under --work, a
temporary directory by default, and only the ones that show a difference stay.
"""
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CRANK = [sys.executable, str(ROOT / "crank")]
TEST_LINE = re.compile(r"(PASS|FAIL)(?: \[[\w-]+\])? t(\d+)$")


def seed_range(text):
    """'0:20' is seeds 0 to 19; '7' is seed 7."""
    first, _, last = text.partition(":")
    return range(int(first), int(last) if last else int(first) + 1)


def sh(command, timeout=300, **options):
    """(exit code, stdout, stderr); the exit code is 'T' after a timeout."""
    try:
        run = subprocess.run([str(part) for part in command], capture_output=True, text=True, timeout=timeout,
                             cwd=ROOT, errors="replace", **options)
    except subprocess.TimeoutExpired:
        return "T", "", ""
    return run.returncode, run.stdout, run.stderr


def verdict(source, path):
    """('ok', '') when the checker accepts the text, else (E-code, message)."""
    sys.path.insert(0, str(ROOT)) if str(ROOT) not in sys.path else None
    from crank_lang.frontend.frontend import Fault
    from tools.checks.conformance import checked
    path = Path(path)
    path.write_text(source)
    try:
        checked(path)
    except Fault as fault:
        return fault.diagnostic.code, fault.diagnostic.message
    return "ok", ""


def run_tests(path, backend, timeout=200):
    """Outcome of every 'test "tN"' of a file: {N: (PASS or FAIL, trap code, output)}.

    A file the checker refuses gives ('none', text); a timeout gives 'timeout'.
    """
    code, out, err = sh([*CRANK, "test", path, "--backend", backend], timeout=timeout)
    if code == "T":
        return "timeout"
    outcomes, lines = {}, []
    for line in out.split("\n"):
        match = TEST_LINE.match(line)
        if match:
            text = "\n".join(lines)
            trap = re.search(r"error\[(\w+)\]", text)
            outcomes[int(match[2])] = (match[1], trap and trap[1], re.sub(r"(?m)^.*error\[.*$", "", text).strip())
            lines = []
        else:
            lines.append(line)
    return outcomes or ("none", (out + err)[:700])


def function_and_test(source, test):
    """The generated function a failing test calls, and the test: both are one line."""
    line = re.search(r'(?m)^test "t%d" .*$' % test, source)[0]
    name = re.search(r"print\(f(\d+)\(", line)[1]
    return re.search(r"(?m)^fn f%s\(.*$" % name, source)[0] + "\n" + line


def compare_backends(program, seeds, seconds, backends, work, prefix, report=print):
    """Run each seed's tests on the interpreter and on every backend; count differences.

    The interpreter is the reference. Functions the checker refuses are removed
    from the program and counted, so a seed still tests the functions it accepts.
    """
    import random
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    start = time.time()
    count = dict(seeds=0, tests=0, trapping=0, refused_functions=0, differences=0)
    for seed in seeds:
        if time.time() - start > seconds:
            break
        count["seeds"] += 1
        source = program(random.Random(seed))
        path = work / f"{prefix}{seed}.crk"
        path.write_text(source)
        reference = run_tests(path, "interpreter")
        while isinstance(reference, tuple):
            lines = source.split("\n")
            refused = {int(number) for number in re.findall(r"\.crk:(\d+):", reference[1])}
            names = [re.match(r"fn (f\d+)\(", lines[number - 1]) for number in refused if number <= len(lines)]
            names = [name[1] for name in names if name]
            if not names:
                report(seed, "REFUSED", reference[1][:300])
                reference = None
                break
            count["refused_functions"] += len(names)
            source = "\n".join(line for line in lines
                               if not any(re.match(r"fn %s\(" % name, line) or "print(%s(" % name in line for name in names))
            path.write_text(source)
            reference = run_tests(path, "interpreter")
        if not isinstance(reference, dict):
            report(seed, "SKIP", str(reference)[:200])
            continue
        count["tests"] += len(reference)
        count["trapping"] += sum(outcome[0] == "FAIL" for outcome in reference.values())
        keep = False
        for backend in backends:
            got = run_tests(path, backend)
            if not isinstance(got, dict):
                report(seed, backend, "NORUN", str(got)[:300])
                keep = True
                continue
            shown = set()
            for test in reference:
                if got.get(test) == reference[test]:
                    continue
                count["differences"] += 1
                keep = True
                both = function_and_test(source, test)
                if both not in shown:
                    shown.add(both)
                    report("!!", seed, backend, f"t{test}", "interpreter", reference[test], "got", got.get(test))
                    report(both[:1800])
        if not keep:
            path.unlink()
    count["seconds"] = int(time.time() - start)
    return count


def arguments(parser, backends="native,direct-wasm"):
    parser.add_argument("--seeds", type=seed_range, default=range(0, 20), metavar="A:B", help="seeds A to B-1 (default 0:20)")
    parser.add_argument("--seconds", type=float, default=600, help="stop starting new seeds after this long")
    parser.add_argument("--backends", default=backends,
                        help="comma-separated: native, wasm (Clang), direct-wasm (default %(default)s)")
    parser.add_argument("--work", type=Path, help="directory for the programs (default: a temporary one)")
    return parser


def work_directory(given):
    """(directory, whether it is ours to delete)."""
    if given:
        return given, False
    import tempfile
    return Path(tempfile.mkdtemp(prefix="crank-review-")), True


def finish(count, work, temporary):
    print(" ".join(f"{name}={value}" for name, value in count.items()))
    bad = count.get("differences", 0) + count.get("stale_accepted", 0)
    if temporary and not bad:
        shutil.rmtree(work, ignore_errors=True)
    elif bad:
        print("kept:", work)
    return 1 if bad else 0
