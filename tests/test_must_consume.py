"""MustConsume (cleanup slice S1): E331 is a frontend check that emits no code.

Host handles (core.host File and DirectoryAccess) are covered by the host-file-* and host-dir-* fixtures."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from crank_lang.frontend.frontend import Fault

ROOT = Path(__file__).resolve().parents[1]
MARKER = "impl cleanup.MustConsume for File {}\n"


def fault(path):
    from tools.checks.conformance import checked
    try: checked(path)
    except Fault as error: return error.diagnostic.code
    return None


class MustConsumeTests(unittest.TestCase):
    def test_reject_fixtures_use_the_cleanup_code_block(self):
        fixtures = sorted((ROOT / "tests/reject").glob("must-consume-*.crk"))
        self.assertGreaterEqual(len(fixtures), 11)
        for path in fixtures:
            with self.subTest(fixture=path.name):
                expected = path.read_text().splitlines()[0].removeprefix("// expect: ").strip()
                self.assertIn(expected, {"E331", "E334"})
                self.assertEqual(fault(path), expected)

    def test_every_normal_exit_kind_has_a_fixture(self):
        names = {path.stem.removeprefix("must-consume-") for path in (ROOT / "tests/reject").glob("must-consume-*.crk")}
        self.assertLessEqual({"fallthrough", "scope-end", "return", "break", "continue", "ignored-result", "assign"}, names)

    def test_without_the_marker_the_rejected_programs_are_accepted_or_fail_elsewhere(self):
        for path in sorted((ROOT / "tests/reject").glob("must-consume-*.crk")):
            with self.subTest(fixture=path.name), tempfile.TemporaryDirectory() as folder:
                source = path.read_text()
                self.assertIn(MARKER, source)
                plain = Path(folder) / "main.crk"
                plain.write_text(source.replace(MARKER, "").replace("impl cleanup.MustConsume for Token {}\n", ""))
                self.assertNotIn(fault(plain), {"E331", "E334"})

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang are required")
    def test_error_path_fixture_agrees_on_four_backends(self):
        from tools.checks import fuzz_differential as fuzz
        source = (ROOT / "tests/pass/must-consume.crk").read_text()
        with tempfile.TemporaryDirectory() as folder:
            results = fuzz.execute(source, folder)
        self.assertEqual(set(results), {"interpreter", "native", "clang-wasm", "direct-wasm"})
        self.assertFalse(fuzz.divergence(results), results)
        self.assertEqual(results["interpreter"]["status"], "exit:0")
        self.assertEqual(results["interpreter"]["output"].decode().split(), ["3", "3", "-1", "0", "1", "4"])

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang are required")
    @unittest.skipIf(sys.platform == "win32", "requires POSIX RLIMIT_NOFILE in a child process")
    def test_every_exit_releases_a_host_handle_on_four_backends(self):
        """200 rounds of success and failure, at least 8 opens each, under 128 descriptors."""
        import resource
        limit = lambda: resource.setrlimit(resource.RLIMIT_NOFILE, (128, resource.getrlimit(resource.RLIMIT_NOFILE)[1]))
        for backend in ("interpreter", "native", "wasm", "direct-wasm"):
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                run = subprocess.run([sys.executable, ROOT / "crank", "run", "--backend", backend, ROOT / "tests/fixtures/host-file-scope.crk"],
                                     input=str(Path(folder) / "data").encode(), cwd=folder, capture_output=True, timeout=300, preexec_fn=limit)
                self.assertEqual(run.returncode, 0, run.stderr.decode())
                self.assertEqual(run.stdout, b"11800\n")

    @unittest.skipUnless(shutil.which("node") and shutil.which("clang"), "Node and Clang are required")
    def test_the_help_for_a_token_beside_storage_can_be_followed(self):
        """A deferred call takes a record of a host token and a Buffer, and ends both on every exit."""
        from tools.checks.conformance import checked
        from tools.checks.fuzz_differential import execute_checked
        text = ('import "core:dir"\nimport "core:fs"\nimport "core:host" as core_host\n'
                "type Side { name: Buffer(u8), root: core_host.DirectoryAccess }\n"
                "fn release(side: Side) {\n    let Side { name, root } = move side\n    print(name.len)\n    dir.discard(move root)\n}\n"
                "fn more(fails: bool) -> fs.Error!void { if fails { fail fs.Error.NotFound } }\n"
                "fn work(host: ref core_host.Host, fails: bool) -> fs.Error!void {\n    mut heap = system_allocator()\n"
                '    let word = clone(mut heap, "ab") catch return\n'
                '    let side = Side { name: move word, root: try dir.open_path(host.anywhere, ".") }\nHERE    try more(fails)\n'
                "    print(side.name[0])\n}\n"
                "fn main(host: core_host.Host) -> fs.Error!void {\n    try work(ref host, false)\n"
                '    work(ref host, true) catch |e| { print(e) }\n    print("live", live_allocations())\n}\n')
        advice = "defer release(move side)"
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "main.crk"
            path.write_text(text.replace("HERE", ""))
            with self.assertRaises(Fault) as raised: checked(path)
            found = raised.exception.diagnostic
            self.assertEqual(found.code, "E331")
            self.assertIn(advice, found.hint)
            self.assertNotIn("fs.discard", found.hint)
            path.write_text(text.replace("HERE", f"    {advice}\n"))
            results = execute_checked(checked(path), Path(root), False)
            for name in ("interpreter", "native"):  # the Wasm runner of this check grants no folder
                with self.subTest(backend=name):
                    self.assertEqual((results[name]["status"], results[name]["output"].decode().splitlines()),
                                     ("exit:0", ["97", "2", "2", "Error.NotFound", "live 0"]))

    def test_marker_emits_no_code(self):
        """Z6: the fixture with and without the marker emits the same C and the same Wasm."""
        from crank_lang.backends.c.backend import build
        from tools.checks.conformance import checked
        from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
        source = (ROOT / "tests/pass/must-consume.crk").read_text()
        self.assertIn(MARKER, source)
        emitted = []
        # One directory for both builds: the debug build of Clang Wasm records its path.
        with tempfile.TemporaryDirectory() as root:
            for text in (source, source.replace(MARKER, "")):
                folder = Path(root) / "work"
                shutil.rmtree(folder, ignore_errors=True)
                folder.mkdir()
                path = Path(folder) / "main.crk"
                path.write_text(text)
                typed = checked(path)
                # Trap sites name source lines, which removing the marker line moves.
                build(typed, Path(folder) / "clang", trap_reports=False)
                build_direct(typed, Path(folder) / "direct")
                files = sorted(p for p in Path(folder).rglob("module.*") if p.suffix in {".c", ".wasm"})
                self.assertTrue(any(p.suffix == ".c" for p in files) and any(p.suffix == ".wasm" for p in files))
                emitted.append({f"{p.parent.name if p.parent.name == 'direct' else 'clang'}/{p.name}": p.read_bytes() for p in files})
        self.assertEqual(emitted[0].keys(), emitted[1].keys())
        self.assertLessEqual({"clang/module.c", "clang/module.wasm", "direct/module.wasm"}, set(emitted[0]))
        for name in emitted[0]:
            self.assertEqual(emitted[0][name], emitted[1][name], name)


if __name__ == "__main__":
    unittest.main()
