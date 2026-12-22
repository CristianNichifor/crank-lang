"""applications/link_check: one program native and as a WASI module that gets one folder."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from check_wasi import wasi_command  # noqa: E402
from crank_lang.backends.shared.wasi_target import WASI_MODULE, wasm_imports  # noqa: E402
from crank_lang.frontend.modules import compile_path  # noqa: E402
from crank_lang.ir.ir import lower  # noqa: E402
from crank_lang.frontend.frontend import Fault  # noqa: E402
from crank_lang.frontend.lockfile import lock_command  # noqa: E402

APPLICATION = ROOT / "applications/link_check"
SAMPLE = APPLICATION / "sample"
EXPECTED = (APPLICATION / "sample.txt").read_text()
BACKENDS = ("clang", "direct")
PROGRAM = "program.exe" if sys.platform == "win32" else "program"
CALLS = {"fd_write", "fd_read", "fd_readdir", "path_open", "path_filestat_get", "fd_filestat_get", "fd_prestat_get",
         "fd_prestat_dir_name", "fd_close", "proc_exit"}


def crank(*arguments, cwd=ROOT):
    return subprocess.run([sys.executable, str(ROOT / "crank"), *map(str, arguments)], cwd=cwd, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=300)


@unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "needs clang and node")
class LinkCheckTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        cls.folder = Path(scratch.name)
        wasm = {backend: ("--target", "wasm", "--wasm-backend", backend) for backend in BACKENDS}
        for name, options in (("native", ("--target", "native")), *((b, wasm[b]) for b in BACKENDS),
                              *((f"{b}-wasi", (*wasm[b], "--wasi")) for b in BACKENDS)):
            built = crank("build", APPLICATION / "main.crk", "--release", *options, "-o", cls.folder / name)
            assert built.returncode == 0, built.stderr

    def commands(self, root):
        """Each way to run the program on root, without a WASI host that lacks it."""
        call = ROOT / "runtime/js/wasm-call.mjs"
        return {"native": [self.folder / "native" / PROGRAM],
                **{b: ["node", call, self.folder / b, "__run"] for b in BACKENDS},
                **{f"{b}-wasi": self.wasi(b, root) for b in BACKENDS}}

    def wasi(self, backend, root=None):
        return wasi_command(self.folder / f"{backend}-wasi/module.wasm", folder=root)

    def run_in(self, root, command):
        return subprocess.run([str(word) for word in command], cwd=root, stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=60)

    def test_every_backend_prints_the_same(self):
        run = crank("run", APPLICATION / "main.crk", cwd=SAMPLE)
        self.assertEqual((run.returncode, run.stdout), (1, EXPECTED), run.stderr)
        for name, command in self.commands(SAMPLE).items():
            with self.subTest(name):
                run = self.run_in(SAMPLE, command)
                self.assertEqual((run.returncode, run.stdout), (1, EXPECTED), run.stderr)

    @unittest.skipIf(sys.platform == "win32", "requires POSIX symlinks and a literal colon in a file name")
    def test_a_tree_with_links_and_odd_names(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "given"
            (root / "deep/er").mkdir(parents=True)
            (root / ".hidden").mkdir()
            (Path(folder) / "secret.md").write_text("secret")
            (root / ".hidden/a.md").write_text("[a](missing.md)")
            (root / "na:me.md").write_text("[a](missing.md)")
            (root / "out.md").symlink_to("../secret.md")
            (root / "up").symlink_to("..")
            (root / "deep/er/a.md").write_text("[a](../../good.md)\r\n[b](..) [c](../../up/secret.md)\n[d](/out.md)")
            (root / "good.md").write_text("[a](deep/er) [b](deep%2Fer/a.md)")
            (root / "good").mkdir()
            expected = ("na:me.md: invalid path\n"
                        "deep/er/a.md:2: ../../up/secret.md: path crosses a symbolic link\n"
                        "deep/er/a.md:3: /out.md: path crosses a symbolic link\n"
                        "2 pages, 6 local links, 3 problems\n")
            for name, command in self.commands(root).items():
                with self.subTest(name):
                    run = self.run_in(root, command)
                    self.assertEqual((run.returncode, run.stdout), (1, expected), run.stderr)
            for path in ("na:me.md", "deep/er/a.md"): (root / path).unlink()
            (root / "deep/er/a.md").touch()
            for name, command in self.commands(root).items():
                with self.subTest(name, problems=0):
                    run = self.run_in(root, command)
                    self.assertEqual((run.returncode, run.stdout), (0, "2 pages, 2 local links, 0 problems\n"), run.stderr)

    def test_without_the_folder_it_says_so(self):
        for backend in BACKENDS:
            with self.subTest(backend):
                run = self.run_in(SAMPLE, self.wasi(backend))
                self.assertEqual((run.returncode, run.stdout), (2, ""))
                self.assertTrue(run.stderr.endswith("link_check: the host gives the program no file access\n"), run.stderr)

    def test_the_module_asks_only_for_what_it_uses(self):
        for backend in BACKENDS:
            with self.subTest(backend):
                imports = wasm_imports((self.folder / f"{backend}-wasi/module.wasm").read_bytes())
                self.assertEqual(sorted(imports), sorted((WASI_MODULE, name) for name in CALLS))

    def test_unit_tests_pass_on_every_backend(self):
        run = crank("test", "--backend", "all", APPLICATION / "checks.crk")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(run.stdout.count("6/6 tests passed"), 4)


class PermissionTests(unittest.TestCase):
    def refusal(self, file, old, new):
        """The code that the program gets with old changed to new in file."""
        with tempfile.TemporaryDirectory() as folder:
            copy = shutil.copytree(APPLICATION, Path(folder) / "link_check")
            text = (copy / file).read_text()
            self.assertEqual(text.count(old), 1)
            (copy / file).write_text(text.replace(old, new))
            self.assertEqual(lock_command(copy, out=lambda line: None), 0)  # the edited root is pinned (E802)
            _, checker, diagnostics, _ = compile_path(copy / "main.crk")
            self.assertEqual([d.message for d in diagnostics], [])
            try: lower(checker)
            except Fault as fault: return fault.diagnostic.code
            return None

    def test_the_table_allows_the_program_and_no_more(self):
        allowed = 'project = ["files", "output"]'
        self.assertIsNone(self.refusal("crank.toml", allowed, allowed))
        self.assertEqual(self.refusal("crank.toml", allowed, 'project = ["files"]'), "E410")
        self.assertEqual(self.refusal("crank.toml", allowed, 'project = ["output"]'), "E410")

    def test_nothing_outside_the_folder_can_be_opened(self):
        with tempfile.TemporaryDirectory() as folder:
            copy = shutil.copytree(APPLICATION, Path(folder) / "link_check")
            text = (copy / "main.crk").read_text().replace("run(host.files, host.stdout)", "elsewhere(host)")
            (copy / "main.crk").write_text(text + '''
fn elsewhere(host: ref core_host.Host) -> Failure!Totals {
    let root = try dir.open_path(host.anywhere, "/etc")
    defer dir.discard(move root)
    return run(root, host.stdout)
}
''', newline="\n")
            _, checker, diagnostics, _ = compile_path(copy / "main.crk")
            self.assertEqual([d.message for d in diagnostics], [])
            with self.assertRaises(Fault) as caught: lower(checker)
            self.assertIn("project uses anywhere, which its permissions do not allow", caught.exception.diagnostic.message)

    def test_the_library_that_reads_the_text_may_not_print(self):
        start = "pub fn next(page: []u8, s: mut Scan) -> option.Option(Link) {\n"
        self.assertEqual(self.refusal("markdown/links.crk", start, start + "    print(page.len)\n"), "E410")


if __name__ == "__main__":
    unittest.main()
