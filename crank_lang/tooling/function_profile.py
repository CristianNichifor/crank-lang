"""Whole-run and per-function native cost for crank profile --functions."""
import subprocess
from pathlib import Path

SCHEMA = "uni.profile.functions"
VERSION = 1


def profile_native(path, folder, data=b"", release=True, top=20):
    from crank_lang.backends.c import backend
    from crank_lang.backends.c.native_build import host_target
    from crank_lang.tooling import native_instruction_profile as native
    from crank_lang.tooling.benchmark_rss import run_with_peak_rss
    from crank_lang.frontend.modules import compile_path
    _, checker, diagnostics, _ = compile_path(Path(path))
    if diagnostics: raise ValueError(diagnostics[0].render(Path(path).read_text(), str(path)))
    backend.build(checker, folder, "native", release)
    program = Path(folder) / host_target().program_name
    report = {"schema": SCHEMA, "version": VERSION, "backend": "native", "program": str(path), "release": release,
              "counters": None, "peak_rss_kib": None, "functions": None, "unavailable": []}
    try:
        counts = native.count(program, data)
        report["counters"] = {name: counts[name] for name in native.EVENTS if name in counts}
        report["exit_status"] = counts["status"]
    except (native.Unavailable, OSError, subprocess.SubprocessError) as error:
        report["unavailable"].append(f"counters: {error}")
    try: report["peak_rss_kib"] = run_with_peak_rss([program], input=data, timeout=300).peak_rss_kib
    except (RuntimeError, OSError, subprocess.SubprocessError) as error:
        report["unavailable"].append(f"peak rss: {error}")
    try:
        rows = native.functions(program, data, top=top)
        if rows is None: report["unavailable"].append("functions: perf is not installed")
        else: report["functions"] = [{"percent": percent, "symbol": symbol} for percent, symbol in rows]
    except (OSError, subprocess.SubprocessError) as error:
        report["unavailable"].append(f"functions: {error}")
    return report


def render(report):
    lines = [f"function profile [native{' release' if report['release'] else ''}] {report['program']}"]
    for name, value in (report["counters"] or {}).items(): lines.append(f"{name:<20}{value:>16}")
    if report["peak_rss_kib"] is not None: lines.append(f"{'peak-rss-kib':<20}{report['peak_rss_kib']:>16}")
    for row in report["functions"] or (): lines.append(f"{row['percent']:>7.2f}%  {row['symbol']}")
    lines += [f"unavailable: {reason}" for reason in report["unavailable"]]
    return "\n".join(lines)
