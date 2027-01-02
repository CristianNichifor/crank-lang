"""applications/search: one program native and as a WASI module that gets one folder."""
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from check_wasi import wasi_command  # noqa: E402
from crank_lang.backends.shared.wasi_target import WASI_MODULE, wasm_imports  # noqa: E402
from crank_lang.frontend.frontend import Fault  # noqa: E402
from crank_lang.frontend.lockfile import lock_command  # noqa: E402
from crank_lang.frontend.modules import compile_path  # noqa: E402
from crank_lang.interpreter.runtime import Interpreter  # noqa: E402
from crank_lang.ir.ir import lower  # noqa: E402

APPLICATION = ROOT / "applications/search"
SAMPLE = APPLICATION / "sample"
EXPECTED = (APPLICATION / "sample.txt").read_text()
BACKENDS = ("clang", "direct")
PROGRAM = "program.exe" if sys.platform == "win32" else "program"
CALLS = {"fd_write", "fd_read", "fd_readdir", "path_open", "path_filestat_get", "fd_filestat_get", "fd_prestat_get",
         "fd_prestat_dir_name", "fd_close", "args_get", "args_sizes_get", "proc_exit"}
USAGE = "search: usage: search [--count | --files-with-matches | --quiet] [--max-count N] [--name PATTERN] TEXT [FOLDER or FILE]\n"


def crank(*arguments, cwd=ROOT):
    return subprocess.run([sys.executable, str(ROOT / "crank"), *map(str, arguments)], cwd=cwd, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=300)


class StreamingCountTests(unittest.TestCase):
    def test_binary_skip_still_reports_a_late_read_failure(self):
        _, checker, diagnostics, _ = compile_path(APPLICATION / "main.crk")
        self.assertFalse(diagnostics)
        program = lower(checker)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "binary"
            path.touch()
            name = os.fsencode(path)
            for args in ((b"-c",), (b"-l",), (b"-q",), (b"-m", b"0"), (b"-m", b"1")):
                with self.subTest(args=args):
                    output, errors = [], io.BytesIO()
                    vm = Interpreter(program, byte_writer=output.append, memory_limit=256 * 1024)
                    vm.program_args = (*args, b"hit", name)
                    # Fill one block, then return a short prefix before the error.
                    reads = [b"hit\0".ljust(65536, b"x"), b"tail", OSError("read failed")]
                    with patch("os.read", side_effect=reads), patch("sys.stderr") as stream:
                        stream.buffer = errors
                        result = vm.run()
                    self.assertIsNone(result.error)
                    self.assertEqual((result.value, output, vm.live), (2, [], 0))
                    self.assertEqual(errors.getvalue(), b"search: " + name + b": input read failed\n")

    def test_zero_limit_checks_files_without_retaining_them(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "long").write_bytes(b"hit" * 100000)
            (root / "another").write_bytes(b"hit")
            run = crank("run", "--steps", "2000000", "--memory-limit", "256KiB",
                        APPLICATION / "main.crk", "--", "-m", "0", "hit", cwd=root)
            self.assertEqual((run.returncode, run.stdout), (1, ""), run.stderr)
            self.assertNotIn("search: ", run.stderr)

    def test_display_limit_discards_the_tail_but_still_checks_for_nul(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "long").write_bytes(b"miss\nfirst hit\n" + b"x" * 300000)
            (root / "early").write_bytes(b"hit\0" + b"x" * 300000)
            (root / "binary").write_bytes(b"hit\n" + b"x" * 300000 + b"\0")
            run = crank("run", "--steps", "2000000", "--memory-limit", "256KiB",
                        APPLICATION / "main.crk", "--", "-m", "1", "hit", cwd=root)
            self.assertEqual((run.returncode, run.stdout), (0, "long:2:7: first hit\n"), run.stderr)
            self.assertNotIn("search: ", run.stderr)

    def test_count_uses_bounded_storage_even_for_a_long_matching_line(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "long").write_bytes(b"hit" * 100000 + b"\nhit")
            run = crank("run", "--steps", "2000000", "--memory-limit", "256KiB",
                        APPLICATION / "main.crk", "--", "-c", "hit", "long", cwd=root)
            self.assertEqual((run.returncode, run.stdout), (0, "long:2\n"), run.stderr)


@unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "needs clang and node")
class SearchTests(unittest.TestCase):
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

    def wasi(self, backend, words, root=None):
        return wasi_command(self.folder / f"{backend}-wasi/module.wasm", words, folder=root)

    def run_in(self, root, command):
        run = subprocess.run([str(word) for word in command], cwd=root, stdin=subprocess.DEVNULL, capture_output=True,
                             timeout=60)
        # Node warns about node:wasi.
        said = [line for line in run.stderr.decode().splitlines(True) if line.startswith("search: ")]
        return run.returncode, run.stdout.decode(), "".join(said)

    def assert_answer(self, root, words, *expected, interpreted=True):
        call = ROOT / "runtime/js/wasm-call.mjs"
        run = [sys.executable, ROOT / "crank", "run", "--steps", "2000000", APPLICATION / "main.crk", "--", *words]
        for name, command in {
                **({"interpreter": run} if interpreted else {}),
                "native": [self.folder / "native" / PROGRAM, *words],
                **{b: ["node", call, self.folder / b, "__run", *words] for b in BACKENDS},
                **{f"{b}-wasi": self.wasi(b, words, root) for b in BACKENDS}}.items():
            with self.subTest(name, words=words):
                self.assertEqual(self.run_in(root, command), expected)

    def check_display_after_short_gaps_whole_vectors_and_tails(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            # The 32- and 64-byte gaps end with LF in the highest lane.
            # Adjacent hits exercise empty gaps and two hits share one line.
            data = bytearray(b"hit\nhit hit\n")
            for gap in (31, 32, 33, 63, 64, 65):
                data.extend(b"x" * (gap - 1) + b"\n")
                data.extend("é😀hit\r\n".encode())
            data.extend(b"\n" * 65 + b"last hit")
            (root / "log").write_bytes(data)
            (root / "binary").write_bytes(data + b"\0")
            expected = ("log:1:1: hit\nlog:2:1: hit hit\n" +
                        "".join(f"log:{n}:3: é😀hit\r\n" for n in (4, 6, 8, 10, 12, 14)) +
                        "log:80:6: last hit\n")
            self.assert_answer(root, ["hit"], 0, expected, "")

    def test_the_sample(self):
        # Search preserves the source bytes, including CR before LF. Use
        # the same input even with a Git checkout configured for CRLF.
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        sample = shutil.copytree(SAMPLE, Path(scratch.name) / "sample")
        for path in sample.rglob("*"):
            if path.suffix in {".txt", ".md", ".csv"}:
                path.write_bytes(path.read_bytes().replace(b"\r\n", b"\n"))
        self.assert_answer(sample, ["pump"], 0, EXPECTED, "")
        self.assert_answer(sample, ["--count", "pump"], 0, "README.md:1\nlog/monday.txt:2\nlog/tuesday.csv:1\n", "")
        self.assert_answer(sample, ["-n", "*.csv", "pump"], 0, EXPECTED.splitlines(True)[-1], "")
        self.assert_answer(sample, ["no such text"], 1, "", "")
        self.assert_answer(sample, ["--lines", "pump"], 2, "", USAGE)

    def check_files_with_matches_preserves_order_filters_and_limits(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "sub").mkdir()
            (root / "sub/a.txt").write_bytes(b"hit\nhit")
            (root / "z.txt").write_bytes(b"hit hit\nhit\n")
            (root / "a.txt").write_bytes(b"no\nhit")
            (root / "b.csv").write_bytes(b"hit\n")
            (root / "empty").touch()
            (root / "binary").write_bytes(b"hit\n\0")
            (root / ".hidden").write_bytes(b"hit")
            self.assert_answer(root, ["--files-with-matches", "hit"], 0, "a.txt\nb.csv\nz.txt\nsub/a.txt\n", "")
            self.assert_answer(root, ["-m", "1", "hit", "-l", "-n", "*.txt"], 0, "a.txt\nz.txt\nsub/a.txt\n", "")
            self.assert_answer(root, ["-l", "hit", "z.txt"], 0, "z.txt\n", "")
            self.assert_answer(root, ["-l", "-m", "0", "hit"], 1, "", "")
            self.assert_answer(root, ["-c", "-l", "hit"], 2, "", USAGE)

    def check_quiet_status_and_filters(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "log.txt").write_bytes(b"hit\nhit")
            for mode in ([], ["-c"], ["-q"], ["-l"]):
                self.assert_answer(root, [*mode, "-n", "*.csv", "hit", "log.txt"], 1, "", "")
            (root / "sub").mkdir()
            (root / "sub/a.txt").write_bytes(b"hit")
            self.assert_answer(root, ["-c", "-n", "?.txt", "hit", "sub/a.txt"], 0, "sub/a.txt:1\n", "")
            (root / "binary").write_bytes(b"hit\n\0")
            self.assert_answer(root, ["--quiet", "hit"], 0, "", "")
            self.assert_answer(root, ["hit", "-q", "log.txt"], 0, "", "")
            self.assert_answer(root, ["-q", "-n", "binary", "hit"], 1, "", "")
            self.assert_answer(root, ["-q", "absent"], 1, "", "")
            self.assert_answer(root, ["-q", "-m", "0", "hit"], 1, "", "")
            self.assert_answer(root, ["-l", "-q", "hit"], 2, "", USAGE)

    def check_list_handles_split_match_and_later_binary_chunk(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "crossing").write_bytes(b"x" * 65534 + b"needle")
            (root / "later").write_bytes(b"x" * 131071 + b"needle\nneedle")
            (root / "binary").write_bytes(b"needle" + b"x" * 131072 + b"\0")
            (root / "partial").write_bytes(b"x" * 65534 + b"ne\nedle")
            self.assert_answer(root, ["-l", "needle"], 0, "crossing\nlater\n", "", interpreted=False)

            self.assert_answer(root, ["-q", "needle", "binary"], 1, "", "", interpreted=False)
            self.assert_answer(root, ["-q", "needle", "crossing"], 0, "", "", interpreted=False)

    def check_count_across_blocks(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            # One matching line covers several reads. A split prefix on the
            # next line must survive even if the previous line also matched.
            (root / "long").write_bytes(b"needle" + b"x" * 131072 + b"needle\nneedle")
            (root / "split").write_bytes(b"needle" + b"x" * 65527 + b"\nneedle\nneedle")
            (root / "binary").write_bytes(b"needle\n" + b"x" * 65536 + b"\0")
            (root / "empty").touch()
            (root / "partial").write_bytes(b"x" * 65534 + b"ne\nedle")
            (root / "exact").write_bytes(b"needle" + b"x" * 65529 + b"\nneedle")
            self.assert_answer(root, ["-c", "needle"], 0, "exact:2\nlong:2\nsplit:3\n", "", interpreted=False)
            self.assert_answer(root, ["-c", "-m", "1", "needle"], 0, "exact:1\nlong:1\nsplit:1\n", "", interpreted=False)
            self.assert_answer(root, ["-c", "-m", "0", "needle"], 1, "", "", interpreted=False)

    def check_display_across_blocks(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            # The first match crosses a read and the second ends at EOF
            # exactly on a block boundary, without a final newline.
            prefix = "é".encode() + b"x" * 65532
            (root / "split").write_bytes(prefix + b"needle\r\n" + b"y" * 65524 + b"needle")
            (root / "binary").write_bytes(b"needle\nneedle\n" + b"x" * 131072 + b"\0")
            expected = (f"split:1:65534: {prefix.decode()}needle\r\n"
                        f"split:2:65525: {'y' * 65524}needle\n")
            self.assert_answer(root, ["-m", "2", "needle"], 0, expected, "", interpreted=False)

    def test_max_count_resets_per_file_and_checks_the_binary_tail(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "sub").mkdir()
            (root / "z").write_bytes(b"first hit\nhit\n")
            (root / "binary").write_bytes(b"hit\nhit\n\0")
            (root / "sub/a").write_bytes(b"hit\nhit")
            (root / "a").write_bytes(b"miss\nhit hit\nhit\nhit")
            self.assert_answer(root, ["--max-count", "1", "hit"], 0,
                               "a:2:1: hit hit\nz:1:7: first hit\nsub/a:1:1: hit\n", "")
            self.assert_answer(root, ["hit", "-c", "-m", "2"], 0, "a:2\nz:2\nsub/a:2\n", "")
            self.assert_answer(root, ["-m", "0", "hit"], 1, "", "")
            self.assert_answer(root, ["-m", "-1", "hit"], 2, "", USAGE)
        # Keep directory-backed Wasm cases in the probe run with the Windows
        # and macOS Node directory adapter.
        self.check_files_with_matches_preserves_order_filters_and_limits()
        self.check_quiet_status_and_filters()
        self.check_list_handles_split_match_and_later_binary_chunk()
        self.check_count_across_blocks()
        self.check_display_across_blocks()
        self.check_display_after_short_gaps_whole_vectors_and_tails()

    @unittest.skipUnless(os.name == "posix" and os.geteuid() != 0, "requires unprivileged POSIX permission checks")
    def test_a_tree_with_unreadable_and_odd_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "given"
            (root / "shut").mkdir(parents=True)
            (root / "deep").mkdir()
            (Path(folder) / "secret").write_text("text")
            (root / "link").symlink_to("../secret")
            (root / "up").symlink_to("..")
            (root / "a.txt").write_bytes(b"no\r\ntext text\r\nlast text")
            (root / "b.txt").write_bytes(b"text\n" * 3 + b"\0")
            (root / "closed.txt").write_text("text")
            (root / "empty").touch()
            (root / "na:me").write_text("text")
            (root / "deep/long").write_text("-" * 700 + "étext\n" + "-- text\n" * 200, encoding="utf-8")
            for name in ("closed.txt", "shut"): (root / name).chmod(0)
            self.addCleanup(lambda: (root / "shut").exists() and (root / "shut").chmod(0o700))
            closed, odd, shut = "search: closed.txt: permission denied\n", "search: na:me: invalid path\n", "search: shut: permission denied\n"
            lines = ["a.txt:2:1: text text\r\n", "a.txt:3:6: last text\n", f"deep/long:1:701: {'-' * 700}étext\n"]
            self.assert_answer(root, ["-n", "*.txt", "text"], 2, "".join(lines[:2]), closed + shut)
            self.assert_answer(root, ["-q", "text"], 2, "", closed + odd + shut)
            self.assert_answer(root, ["-l", "text"], 2, "a.txt\ndeep/long\n", closed + odd + shut)
            self.assert_answer(root, ["-c", "text"], 2, "a.txt:2\ndeep/long:201\n", closed + odd + shut)
            self.assert_answer(root, ["--", "-- text"], 2, "".join(f"deep/long:{n}:1: -- text\n" for n in range(2, 202)),
                               closed + odd + shut)
            for name in ("closed.txt", "shut"): (root / name).chmod(0o700)
            (root / "na:me").unlink()
            self.assert_answer(root, ["étext"], 0, lines[2], "")

    @unittest.skipUnless(os.name == "posix", "requires POSIX path names and chmod denials")
    def test_a_place_that_the_user_names(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "here").mkdir()
            (Path(folder) / "there").mkdir()
            (Path(folder) / "there/a.txt").write_text("no\ntext\n")
            here, there = Path(folder) / "here", Path(folder) / "there"
            call = ROOT / "runtime/js/wasm-call.mjs"
            for place, shown in ((there, f"{there}/a.txt"), ("../there", "../there/a.txt"), ("../there/", "../there/a.txt"), (there / "a.txt", there / "a.txt")):
                for name, command in {
                        "interpreter": [sys.executable, ROOT / "crank", "run", APPLICATION / "main.crk", "--", "text", place],
                        "native": [self.folder / "native" / PROGRAM, "text", place],
                        **{b: ["node", call, self.folder / b, "__run", "text", place] for b in BACKENDS}}.items():
                    with self.subTest(name, place=place):
                        self.assertEqual(self.run_in(here, command), (0, f"{shown}:2:1: text\n", ""))
            (there / "closed").write_text("text")
            (there / "closed").chmod(0)
            for place, why in (("../nothing", "no such file or directory"), ("../there/a.txt/b", "path is not a directory"), ("../there/closed", "permission denied")):
                if place.endswith("closed") and os.geteuid() == 0: continue
                with self.subTest("refused", place=place):
                    found = self.run_in(here, [self.folder / "native" / PROGRAM, "text", place])
                    self.assertEqual(found, (2, "", f"search: {place}: {why}\n"))
            (there / "closed").unlink()
            for backend in BACKENDS:
                with self.subTest(f"{backend}-wasi"):
                    self.assertEqual(self.run_in(here, self.wasi(backend, ["text", str(there)], here)),
                                     (2, "", f"search: {there}: the host gives the program no access to this path\n"))
                    given = wasi_command(self.folder / f"{backend}-wasi/module.wasm", ["text", "/logs"], folder=there, guest="/logs")
                    self.assertEqual(self.run_in(here, given), (0, "/logs/a.txt:2:1: text\n", ""))

    def test_output_larger_than_one_piece(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "a").write_bytes(b"text\n" + b"-" * 200000 + b"text\n")
            (root / "b").write_bytes(b"text\n" * 20000)
            (root / "c").write_text("last text")
            lines = ["a:1:1: text\n", f"a:2:200001: {'-' * 200000}text\n", *(f"b:{n}:1: text\n" for n in range(1, 20001)), "c:1:6: last text\n"]
            self.assert_answer(root, ["text"], 0, "".join(lines), "", interpreted=False)

    def test_without_the_folder_it_says_so(self):
        for backend in BACKENDS:
            with self.subTest(backend):
                self.assertEqual(self.run_in(SAMPLE, self.wasi(backend, ["pump"])),
                                 (2, "", "search: the host gives the program no file access\n"))

    def test_the_module_asks_only_for_what_it_uses(self):
        for backend in BACKENDS:
            with self.subTest(backend):
                imports = wasm_imports((self.folder / f"{backend}-wasi/module.wasm").read_bytes())
                self.assertEqual(sorted(imports), sorted((WASI_MODULE, name) for name in CALLS))

    def test_unit_tests_pass_on_every_backend(self):
        run = crank("test", "--backend", "all", APPLICATION / "checks.crk")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(run.stdout.count("10/10 tests passed"), 4)


class PermissionTests(unittest.TestCase):
    def refusal(self, file, old, new):
        """The code that the program gets with old changed to new in file."""
        with tempfile.TemporaryDirectory() as folder:
            copy = shutil.copytree(APPLICATION, Path(folder) / "search")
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
        rights = ("files", "anywhere", "output", "args")
        allowed = 'project = ["files", "anywhere", "output", "args"]'
        self.assertIsNone(self.refusal("crank.toml", allowed, allowed))
        for left_out in rights:
            fewer = ", ".join(f'"{right}"' for right in rights if right != left_out)
            self.assertEqual(self.refusal("crank.toml", allowed, f"project = [{fewer}]"), "E410", left_out)

    def test_the_library_that_reads_the_files_may_not_print(self):
        start = "pub fn count_newlines(text: []u8) -> u64 {\n"
        self.assertEqual(self.refusal("matching/find.crk", start, start + "    print(text.len)\n"), "E410")


if __name__ == "__main__":
    unittest.main()
