"""applications/formatter: the same bytes and the same refusals as crank fmt."""
import functools
import os
from pathlib import Path
import random
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from check_wasi import wasi_command  # noqa: E402
from crank_lang.frontend.frontend import Parser, lex  # noqa: E402
from crank_lang.tooling.source_formatter import format_source  # noqa: E402

APPLICATION = ROOT / "applications/formatter"
PROGRAM = "program.exe" if sys.platform == "win32" else "program"
REFUSED = re.compile(r"(.*\.crk):(\d+):(\d+): (E\d+): (.*)")
REFUSALS = ROOT / "tests/fixtures/formatter-refusals.txt"
UNTIDY = "fn main(){\nlet sum=1+2*3   // seven\n\n\n      print(sum)\n}"


def crank(*arguments):
    return subprocess.run([sys.executable, str(ROOT / "crank"), *map(str, arguments)], cwd=ROOT, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=300)


def damaged(source, random):
    """source with other blanks and blank lines between the same tokens."""
    tokens, diagnostics = lex(source)
    if diagnostics: return source
    out, before = [], None
    for token, after in zip(tokens, tokens[1:]):
        if token.kind == "space":
            if before is None or before.kind == "nl": out.append(random.choice(["", " ", "  ", "\t", " " * 10]))
            elif after.kind in ("nl", "eof"): out.append(random.choice(["", " "]))
            else:
                apart = [t.text for t in lex(before.text + after.text)[0]][:-1] == [before.text, after.text]
                out.append(random.choice(["", " ", "\t ", "   "] if apart else [" ", "\t ", "   "]))
        elif token.kind == "nl" and before is not None and before.kind != "comment":
            out.append(random.choice(["", "", " ", "\t"]) + "\n" + random.choice([""] * 8 + ["\n", "\n  \n\n"]))
        elif token.kind == "comment": out.append(token.text + random.choice(["", "", " ", "\t "]))
        else: out.append(token.text)
        before = token
    text = "".join(out)
    return text.replace("\n", "\r\n") if random.random() < 0.1 and "\r" not in text else text


def refusal(source):
    """The code, line, column and message of the first diagnostic of crank fmt."""
    source = source.replace("\r\n", "\n").replace("\r", "\n")
    diagnostics = lex(source)[1]
    if not diagnostics:
        parser = Parser(source)
        parser.program()
        diagnostics = parser.diagnostics
    first = diagnostics[0]
    return first.code, first.token.line, first.token.col, first.message


@unittest.skipUnless(shutil.which("clang"), "needs clang")
class FormatterApplicationTests(unittest.TestCase):
    wanted = staticmethod(functools.cache(format_source))

    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        cls.folder = Path(scratch.name)
        cls.build("native", "--target", "native")
        listed = subprocess.run(["git", "ls-files", "*.crk"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.split()
        cls.sources = {name: (ROOT / name).read_bytes().decode() for name in listed}
        cls.some_damaged = {name: damaged(cls.sources[name], random.Random(name)) for name in listed[::8]}

    @classmethod
    def build(cls, name, *options):
        built = crank("build", APPLICATION / "main.crk", "--release", *options, "-o", cls.folder / name)
        assert built.returncode == 0, built.stderr

    def run_in(self, root, *words, command=None):
        command = command or [self.folder / "native" / PROGRAM]
        run = subprocess.run([*map(str, command), *words], cwd=root, stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
        said = [line for line in run.stderr.decode().splitlines() if ".crk" in line or line.startswith("formatter: ")]
        return run.returncode, said

    def assert_agrees(self, sources, command=None):
        """command gives, for a folder, the program that runs in it; without it that is the native one."""
        with tempfile.TemporaryDirectory() as folder:
            for name, source in sources.items():
                (Path(folder) / name).parent.mkdir(parents=True, exist_ok=True)
                (Path(folder) / name).write_bytes(source.encode())
            wanted = {name: self.wanted(source) for name, source in sources.items()}
            status, said = self.run_in(folder, command=[*(command(folder) if command else [self.folder / "native" / PROGRAM]), "."])
            refused = {name: refusal(sources[name]) for name, text in wanted.items() if text is None}
            matches = [REFUSED.fullmatch(line) for line in said]
            self.assertNotIn(None, matches, said[:5])
            self.assertEqual({m[1].replace("\\", "/"): (m[4], int(m[2]), int(m[3]), m[5]) for m in matches}, refused)
            self.assertEqual(status, 1 if refused else 0)
            for name, text in wanted.items():
                written = (Path(folder) / name).read_bytes().decode()
                if written != (sources[name] if text is None else text): self.fail(f"{name} differs from crank fmt")

    def test_every_file_of_the_repository(self):
        self.assert_agrees(self.sources)

    def test_every_kind_of_refusal(self):
        lines = REFUSALS.read_text().splitlines()
        self.assert_agrees({f"{number}.crk": line for number, line in enumerate(lines, 1)})

    def test_damaged_files(self):
        self.assert_agrees(self.some_damaged)

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("node"), "needs a WASI host with folders")
    def test_damaged_files_on_direct_wasm(self):
        # crank test runs the checks as a module of the Node host, so this one build is for WASI.
        self.build("wasi", "--target", "wasm", "--wasm-backend", "direct", "--wasi")
        module = self.folder / "wasi/module.wasm"
        self.assert_agrees(self.some_damaged, lambda folder: wasi_command(module, folder=folder))

    def test_check_writes_nothing(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "deep").mkdir()
            (root / "deep/a.crk").write_text(UNTIDY)
            (root / "b.crk").write_text("fn main(")
            (root / "c.txt").write_text(UNTIDY)
            refused = "b.crk:1:9: E002: Expected an identifier"
            self.assertEqual(self.run_in(root, "--check", "."), (1, [refused, "deep/a.crk: needs formatting"]))
            self.assertEqual((root / "deep/a.crk").read_text(), UNTIDY)
            self.assertEqual(self.run_in(root, "."), (1, [refused]))
            self.assertEqual(self.run_in(root, "--check", "--skip-invalid", "."), (0, []))
            self.assertEqual((root / "c.txt").read_text(), UNTIDY)

    def test_what_cannot_be_read(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "a.crk").write_text(UNTIDY)
            (root / "bytes.crk").write_bytes(b"// \xff\n")
            self.assertEqual(self.run_in(root, "none.crk", "a.crk"), (2, ["none.crk: no such file or directory"]))
            self.assertEqual((root / "a.crk").read_text(), format_source(UNTIDY))
            self.assertEqual(self.run_in(root, "bytes.crk"), (1, ["bytes.crk:1:4: E001: the file is not UTF-8 text"]))
            usage = "formatter: usage: formatter [--check] [--skip-invalid] FILE or FOLDER ..."
            self.assertEqual(self.run_in(root), (2, [usage]))
            self.assertEqual(self.run_in(root, "--other", "a.crk"), (2, [usage]))

    @unittest.skipUnless(os.name == "posix", "needs POSIX modes and links")
    def test_modes_stay_and_links_are_not_followed(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "a.crk").write_text(UNTIDY)
            (root / "a.crk").chmod(0o755)
            (root / "link.crk").symlink_to("a.crk")
            self.assertEqual(self.run_in(root, "link.crk"), (2, ["link.crk: path crosses a symbolic link"]))
            self.assertEqual(self.run_in(root, "a.crk"), (0, []))
            self.assertEqual((root / "a.crk").stat().st_mode & 0o777, 0o755)


@unittest.skipUnless(shutil.which("clang") and shutil.which("node"), "needs clang and node")
class FormatterUnitTests(unittest.TestCase):
    def test_unit_tests_pass_on_every_backend(self):
        run = crank("test", "--backend", "all", APPLICATION / "checks.crk")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(run.stdout.count("11/11 tests passed"), 4)


if __name__ == "__main__":
    unittest.main()
