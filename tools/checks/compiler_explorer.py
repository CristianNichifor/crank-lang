"""Optional, hand-run check: send emitted C to compilers on Compiler Explorer.

Takes one C file (as written by `crank build FILE --emit c`) or a .crk file,
which is built with `--emit c --release` into a temporary directory first. The
emitted module.c is one self-contained translation unit, so it is sent as is.

This sends the code to a public outside service (https://godbolt.org). Never run
it from CI; run it by hand and only on code that may be shared.
"""
import argparse
import json
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASE_URL = "https://godbolt.org"
USER_AGENT = "crank-emitted-c-check"
GCC_FLAGS = "-std=c11 -O2 -Wall"
MSVC_FLAGS = "/std:c11 /W3"

# label -> (regex on the compiler name, flag set); the newest numbered version wins.
DEFAULT_SPECS = {
    "gcc": (r"^x86-64 gcc \d", GCC_FLAGS),
    "clang": (r"^x86-64 clang \d", GCC_FLAGS),
    "msvc": (r"^x64 msvc v19", MSVC_FLAGS),
    "arm64-gcc": (r"^ARM64 gcc \d", GCC_FLAGS),
    "riscv64-gcc": (r"^RISC-V \(64-bits\) gcc \d", GCC_FLAGS),
}
SKIP = ("trunk", "assertions", "wine", "morello")
VERSION = re.compile(r"(?:gcc|clang|msvc)\s+v?(\d+(?:\.\d+)*)", re.I)

ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
ABS_PATH = re.compile(r"(?<![\w.])(?:[A-Za-z]:)?[\\/](?:[\w.+@~-]+[\\/])+")
LINE_DIRECTIVE = re.compile(r'^(\s*#\s*line\s+\d+\s+)"[^"]*"', re.M)


def strip_paths(text):
    """Cleanup directory parts of absolute paths so no local path leaves the machine."""
    return ABS_PATH.sub("", text)


def sanitize_source(source):
    return LINE_DIRECTIVE.sub(lambda m: m.group(1) + '"module.crk"', source)


def version_key(compiler):
    """Numeric version from the name; "latest" aliases rank above any number."""
    name = compiler.get("name", "")
    found = VERSION.search(name)
    numbers = tuple(int(n) for n in found.group(1).split(".")) if found else (0,)
    return ("latest" in name.lower(), numbers)


def select_compilers(listing, specs=DEFAULT_SPECS):
    """Resolve each spec label to the newest matching compiler; returns (label, id, name, flags)."""
    chosen = []
    for label, (pattern, flags) in specs.items():
        found = [c for c in listing
                 if re.search(pattern, c.get("name", ""), re.I)
                 and not any(word in c.get("name", "").lower() for word in SKIP)]
        if not found:
            chosen.append((label, None, None, flags))
            continue
        best = max(found, key=version_key)
        chosen.append((label, best["id"], best["name"], flags))
    return chosen


def http(method, url, body=None):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, method=method, headers={
        "Accept": "application/json", "Content-Type": "application/json",
        "User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.loads(response.read().decode())


def list_compilers(base=BASE_URL):
    return http("GET", f"{base}/api/compilers/c?fields=id,name,semver,instructionSet")


def build_request(source, flags):
    return {"source": source, "lang": "c", "options": {
        "userArguments": flags,
        "filters": {"binary": False, "execute": False, "intel": False, "demangle": False,
                    "labels": True, "libraryCode": False, "directives": True, "commentOnly": True}}}


def compile_one(compiler_id, source, flags, base=BASE_URL):
    return http("POST", f"{base}/api/compiler/{compiler_id}/compile", build_request(source, flags))


def diagnostic_lines(result):
    lines = []
    for stream in ("buildResult", None):
        holder = result.get("buildResult", {}) if stream else result
        for key in ("stderr", "stdout"):
            for item in holder.get(key) or []:
                text = item.get("text", "") if isinstance(item, dict) else str(item)
                lines.append(strip_paths(ANSI.sub("", text)).rstrip())
    return [line for line in lines if line.strip()]


def summarize(result, limit=5):
    """(passed, first lines): errors first, else the first lines of output."""
    passed = result.get("code") == 0
    lines = diagnostic_lines(result)
    errors = [l for l in lines if re.search(r"\berror\b|\bfatal\b|C\d{4}", l)]
    return passed, (errors or ([] if passed else lines))[:limit]


def format_report(rows):
    out = []
    for label, name, passed, lines in rows:
        out.append(f"{'PASS' if passed else 'FAIL'}  {label}  ({name})")
        out.extend(f"      {line}" for line in lines)
    failed = sum(1 for row in rows if not row[2])
    out.append(f"{len(rows) - failed} passed, {failed} failed")
    return "\n".join(out)


def emit_c(crk):
    with tempfile.TemporaryDirectory(prefix="crank-ce-") as tmp:
        built = subprocess.run([sys.executable, str(ROOT / "crank.py"), "build", str(crk),
                                "--emit", "c", "--release", "-o", tmp],
                               capture_output=True, text=True)
        if built.returncode:
            raise SystemExit("crank build failed:\n" + strip_paths(built.stdout + built.stderr))
        return (Path(tmp) / "module.c").read_text()


def run(args, out=print):
    listing = list_compilers(args.url)
    if args.list_compilers:
        for compiler in sorted(listing, key=lambda c: c["name"]):
            out(f"{compiler['id']}\t{compiler['name']}")
        return 0
    path = Path(args.file)
    source = emit_c(path) if path.suffix == ".crk" else path.read_text()
    source = sanitize_source(source)
    if args.compilers:
        by_id = {c["id"]: c for c in listing}
        chosen = [(cid, cid, by_id.get(cid, {}).get("name", cid),
                   MSVC_FLAGS if "msvc" in cid or "vc" in by_id.get(cid, {}).get("name", "").lower()
                   else GCC_FLAGS) for cid in args.compilers]
    else:
        chosen = select_compilers(listing)
    rows = []
    for index, (label, cid, name, default_flags) in enumerate(chosen):
        if cid is None:
            rows.append((label, "not found", False, ["no matching compiler in /api/compilers/c"]))
            continue
        if index:
            time.sleep(args.delay)
        try:
            result = compile_one(cid, source, args.flags or default_flags, args.url)
        except (urllib.error.URLError, TimeoutError, ValueError) as error:
            rows.append((label, name, False, [f"request failed: {error}"]))
            continue
        passed, lines = summarize(result)
        rows.append((label, name, passed, lines))
    out(format_report(rows))
    return 0 if all(row[2] for row in rows) else 1


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("file", nargs="?", help="emitted module.c, or a .crk file to emit first")
    p.add_argument("--compilers", nargs="+", metavar="ID",
                   help="Compiler Explorer compiler ids (default: newest GCC, Clang, MSVC x64, ARM64 GCC, RISC-V GCC)")
    p.add_argument("--flags", help=f"override flags (default {GCC_FLAGS!r}; MSVC {MSVC_FLAGS!r})")
    p.add_argument("--list-compilers", action="store_true", help="print C compiler ids and exit")
    p.add_argument("--delay", type=float, default=2.0, help="seconds between requests (default 2)")
    p.add_argument("--url", default=BASE_URL, help="Compiler Explorer base URL")
    args = p.parse_args(argv)
    if not args.file and not args.list_compilers:
        p.error("a file is required unless --list-compilers is given")
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
