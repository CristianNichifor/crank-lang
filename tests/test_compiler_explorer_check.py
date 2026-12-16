"""Compiler Explorer check: parsing and report, with canned responses and no network."""
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("compiler_explorer", ROOT / "tools/checks/compiler_explorer.py")
ce = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ce)

LISTING = [
    {"id": "g132", "name": "x86-64 gcc 13.2", "semver": "13.2"},
    {"id": "g1410", "name": "x86-64 gcc 14.10", "semver": "14.10"},
    {"id": "gsnapshot", "name": "x86-64 gcc (trunk)", "semver": "trunk"},
    {"id": "clang19", "name": "x86-64 clang 19.1.0", "semver": "19.1.0"},
    {"id": "g99", "name": "x86-64 gcc 9.5", "semver": "9.5"},
    {"id": "vc_old", "name": "x64 msvc v19.14 (ex-WINE)"},
    {"id": "vc_v19_40", "name": "x64 msvc v19.40 VS17.10"},
    {"id": "vc_v19_latest_x64", "name": "x64 msvc v19.latest"},
    {"id": "carm64g1620", "name": "ARM64 GCC 16.2.0"},
    {"id": "carm64g992", "name": "ARM64 GCC 9.2.0"},
    {"id": "morello", "name": "ARM64 Morello GCC 99.0"},
    {"id": "rv64-cgcc1620", "name": "RISC-V (64-bits) gcc 16.2.0"},
    {"id": "rv64-cgcc1220", "name": "RISC-V (64-bits) gcc 12.2.0"},
    {"id": "rv64-trunk", "name": "RISC-V (64-bits) gcc (trunk)"},
]

FAIL = {"code": 1, "stdout": [], "stderr": [
    {"text": "/tmp/compiler-explorer-compiler1/example.c:3:10: fatal error: unistd.h: No such file"},
    {"text": "\x1b[1mnote\x1b[0m: other"}]}
PASS = {"code": 0, "stdout": [], "stderr": [{"text": "warning: unused"}]}


def test_select_newest_and_missing():
    chosen = {label: cid for label, cid, _, _ in ce.select_compilers(LISTING)}
    assert chosen["gcc"] == "g1410"
    assert chosen["clang"] == "clang19"
    assert chosen["msvc"] == "vc_v19_latest_x64"
    assert chosen["riscv64-gcc"] == "rv64-cgcc1620"
    assert chosen["arm64-gcc"] == "carm64g1620"


def test_msvc_without_latest_skips_wine():
    listing = [x for x in LISTING if x["id"] != "vc_v19_latest_x64"]
    assert {l: c for l, c, _, _ in ce.select_compilers(listing)}["msvc"] == "vc_v19_40"


def test_list_compilers_needs_no_file(monkeypatch):
    monkeypatch.setattr(ce, "list_compilers", lambda base: LISTING)
    lines = []
    args = ce.argparse.Namespace(file=None, compilers=None, flags=None,
                                 list_compilers=True, delay=0, url="x")
    assert ce.run(args, out=lines.append) == 0
    assert "vc_v19_latest_x64\tx64 msvc v19.latest" in lines


def test_summarize_strips_paths_and_picks_errors():
    passed, lines = ce.summarize(FAIL)
    assert not passed
    assert lines == ["example.c:3:10: fatal error: unistd.h: No such file"]
    assert ce.summarize(PASS) == (True, [])


def test_sanitize_source_drops_line_paths():
    assert ce.sanitize_source('#line 4 "/home/x/a.crk"\nint x;') == '#line 4 "module.crk"\nint x;'


def test_request_flags():
    body = ce.build_request("int x;", ce.MSVC_FLAGS)
    assert body["options"]["userArguments"] == "/std:c11 /W3"


def test_run_report_without_network(monkeypatch, tmp_path):
    source = tmp_path / "module.c"
    source.write_text("int main(void){return 0;}\n")
    monkeypatch.setattr(ce, "list_compilers", lambda base: LISTING)
    monkeypatch.setattr(ce, "compile_one",
                        lambda cid, src, flags, base: PASS if cid == "g1410" else FAIL)
    monkeypatch.setattr(ce.time, "sleep", lambda s: None)
    lines = []
    args = ce.argparse.Namespace(file=str(source), compilers=None, flags=None,
                                 list_compilers=False, delay=0, url="x")
    assert ce.run(args, out=lines.append) == 1
    report = lines[0]
    assert "PASS  gcc  (x86-64 gcc 14.10)" in report
    assert "FAIL  clang" in report
    assert "1 passed, 4 failed" in report
