"""core:fs and core:dir under --wasi: files beneath the directory the host gives, and no other."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from check_wasi import wasi_command  # noqa: E402
from crank_lang.backends.shared.wasi_target import WASI_MODULE, wasm_imports  # noqa: E402
from tests import test_dir_capabilities, test_file_errors  # noqa: E402

FIXTURE = ROOT / "tests/fixtures/wasi-files.crk"
PROBE = ROOT / "tests/support/wasi-files-probe.mjs"
BACKENDS = ("clang", "direct")
LONG = "a" * 300

# The same answer natively and under --wasi.
SHARED = {
    "rplain.txt": "plain", "rsub/inner/deep.txt": "deep", "r./sub//inner/./deep.txt": "deep",
    "fplain.txt": "plain", "fsub/inner/deep.txt": "deep", "dsub/inner": "deep",
    "r": "NotFound", "r.": "IsDirectory", "rsub/": "IsDirectory", "rplain.txt/": "NotDirectory",
    "rmissing": "NotFound", "fmissing": "NotFound", "dmissing": "NotFound", "rmissing/x": "NotFound",
    "rdenied": "PermissionDenied", "fdenied": "PermissionDenied", "dclosed": "PermissionDenied", "rclosed/x": "PermissionDenied",
    "rsub": "IsDirectory", "fsub": "IsDirectory", "rplain.txt/x": "NotDirectory", "dplain.txt": "NotDirectory",
    "fzpipe": "NotRegularFile", "dzpipe": "NotDirectory", "r" + LONG: "InvalidPath", "rloop": "SymbolicLink",
    "f../plain.txt": "PathEscapes", "f/etc/passwd": "PathEscapes",
    "fout/secret": "SymbolicLink", "dout": "SymbolicLink", "dup": "SymbolicLink", "fsecret": "SymbolicLink",
    "fsub/up/secret": "SymbolicLink",
    "cplain.txt": "new", "cmade": "new", "cmade ": "new", "nmade": "AlreadyExists", "nloop": "AlreadyExists", "nfresh": "",
    "nsecret": "AlreadyExists", "csub": "IsDirectory", "cmissing/x": "NotFound", "cclosed/x": "PermissionDenied",
    "cdenied": "PermissionDenied", "cplain.txt/x": "NotDirectory", "cloop": "SymbolicLink",
    "lempty": "", "lsub": "dinner\nlup", "lmissing": "NotFound", "lclosed": "PermissionDenied",
    "csub/made": "new", "nsub/fresh": "", "csub/inner/made": "new", "csub/inner/deep.txt": "new", "nsub/inner/made": "AlreadyExists",
    "cnone/": "IsDirectory", "nnone/": "IsDirectory", "csub/": "IsDirectory", "cplain.txt/": "IsDirectory", "cnone/x/": "NotFound",
    "c.": "IsDirectory", "n.": "AlreadyExists", "n./": "AlreadyExists", "nsub/.": "AlreadyExists", "nnone/.": "NotFound", "n": "NotFound",
}
# Under --wasi core.fs follows no link and names nothing outside (SPEC.md, "Files under --wasi").
REFUSED = {
    "r..": "PermissionDenied", "rsub/../plain.txt": "PermissionDenied", "r../outside/secret": "PermissionDenied",
    "r/etc/passwd": "PermissionDenied", "c/tmp/x": "PermissionDenied", "c../outside/made": "PermissionDenied",
    "n../outside/made": "PermissionDenied", "rout/secret": "SymbolicLink", "rsecret": "SymbolicLink",
    "rsub/up/secret": "SymbolicLink", "csecret": "SymbolicLink", "cout/made": "SymbolicLink", "nout/made": "SymbolicLink",
}
PRIVILEGED = os.geteuid() == 0  # root passes every permission check


def build(source, out, *extra):
    return subprocess.run([sys.executable, str(ROOT / "crank"), "build", str(source), "-o", str(out), *extra],
                          capture_output=True, text=True, timeout=180)


def build_tree(folder):
    root = test_dir_capabilities.build_tree(folder)
    (root / "denied").write_text("denied\n")
    (root / "denied").chmod(0)
    (root / "closed").mkdir(mode=0)
    (root / "loop").symlink_to("loop")
    return root


def outside(root):
    return {path.name: path.read_bytes() for path in (root.parent / "outside").iterdir()}


def node_command(module, args, root):
    return ["node", str(ROOT / "tools/wasi-run.mjs"), f"--dir={root}::.", str(module), *args]


class WasiFileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.scratch.cleanup)
        cls.built = {}
        for name, *extra in (("native",), *((b, "--target", "wasm", "--wasi", "--wasm-backend", b) for b in BACKENDS)):
            result = build(FIXTURE, Path(cls.scratch.name) / name, *extra)
            assert result.returncode == 0, result.stderr
            cls.built[name] = Path(cls.scratch.name) / name / ("module.wasm" if extra else "program")

    def tree(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = build_tree(folder.name)
        self.addCleanup((root / "closed").chmod, 0o700)
        return root

    def answers(self, command, root, count):
        run = subprocess.run(command, cwd=root, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr.decode())
        return run.stdout.decode()

    def expect(self, cases):
        return "".join(f"Failure.{text}\n" if text[:1].isupper() else text + ("\n\n" if text else "\n")
                       for text in cases.values())

    def test_imports_are_wasi_only(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                self.assertEqual({module for module, _ in wasm_imports(self.built[backend].read_bytes())}, {WASI_MODULE})

    def test_answers_match_native_and_nothing_outside_is_reached(self):
        shared = {case: text for case, text in SHARED.items()
                  if not (PRIVILEGED and ("denied" in case or "closed" in case))}
        root = self.tree()
        self.assertEqual(self.answers([self.built["native"], *shared], root, len(shared)), self.expect(shared))
        cases = {**shared, **REFUSED}
        for backend in BACKENDS:
            for host, command in (("reference", lambda m, r: wasi_command(m, cases, folder=r)),
                                  ("node", lambda m, r: node_command(m, cases, r))):
                with self.subTest(backend=backend, host=host):
                    root = self.tree()
                    before = outside(root)
                    self.assertEqual(self.answers(command(self.built[backend], root), root, len(cases)), self.expect(cases))
                    self.assertEqual(outside(root), before)
                    self.assertTrue((root / "secret").is_symlink())

    def test_only_the_directory_given_as_the_working_one_is_used(self):
        for backend in BACKENDS:
            for guest, text in (("/", "plain\n\nplain\n\n"), ("data", "Failure.Unavailable\n" * 2), (None, "Failure.Unavailable\n" * 2)):
                with self.subTest(backend=backend, guest=guest):
                    root = self.tree()
                    command = wasi_command(self.built[backend], ["rplain.txt", "fplain.txt"],
                                           **({"folder": root, "guest": guest} if guest else {}))
                    self.assertEqual(self.answers(command, root, 2), text)

    def probe(self, backend, root, swap, *cases):
        run = subprocess.run(["node", str(PROBE), str(self.built[backend]), str(root), swap, *cases],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        return run.stdout, json.loads(next(line for line in run.stderr.splitlines() if line.startswith("{")))  # node:wasi warns too

    def test_every_handle_is_closed_and_asks_for_the_rights_it_uses(self):
        writes = 1 << 6 | 1 << 8 | 1 << 9 | 1 << 10 | 1 << 19 | 1 << 22 | 1 << 25 | 1 << 26
        reading = [case for case in (*SHARED, *REFUSED) if case[0] not in "cn"]
        writing = [case for case in (*SHARED, *REFUSED) if case[0] in "cn"]
        for backend in BACKENDS:
            for cases in (reading, writing):
                with self.subTest(backend=backend, writes=cases is writing):
                    _, seen = self.probe(backend, self.tree(), "", *cases)
                    self.assertEqual(seen["left"], 0)
                    self.assertGreater(len(seen["opened"]), 10)
                    for request in seen["opened"]:
                        self.assertEqual(request["follow"], 0)
                        self.assertNotIn("/", request["name"])
                        self.assertNotEqual(request["name"], "..")
                        if cases is reading:
                            self.assertEqual((int(request["rights"]) | int(request["inheriting"])) & writes, 0, request)

    def test_a_link_swapped_in_never_gives_what_is_outside(self):
        # node:wasi follows a link it is told not to follow, so only the check after the open stops it.
        # A file that is back by then is another one than was opened, so the module looks again.
        cases = [("rplain.txt", "plain.txt", "../outside/secret", "plain"), ("fplain.txt", "plain.txt", "../outside/secret", "plain"),
                 ("cplain.txt", "plain.txt", "../outside/secret", "new"), ("dsub/inner", "sub", "../outside", "deep"),
                 ("lsub", "sub", "../outside", "dinner\nlup"), ("rsub/inner/deep.txt", "sub", "../outside", "deep")]
        for backend in BACKENDS:
            for case, name, target, answer in cases:
                for back, text, times in (("", "Failure.SymbolicLink\n", 1), ("!15", answer + "\n\n", 15),
                                          ("!16", "Failure.OpenFailed\n", 16)):
                    with self.subTest(backend=backend, case=case, back=back):
                        root = self.tree()
                        output, seen = self.probe(backend, root, f"{name}={target}{back}", case)
                        self.assertEqual((output, seen["left"], seen["swapped"]), (text, 0, times))
                        self.assertEqual(outside(root), {"secret": b"secret\n"})

    def test_only_a_name_that_is_no_link_is_made(self):
        for backend in BACKENDS:
            for name in ("plain.txt", "none"):
                for back, text in (("", "Failure.SymbolicLink\n"), ("!1", "new\n\n")):
                    with self.subTest(backend=backend, name=name, back=back):
                        root = self.tree()
                        output, seen = self.probe(backend, root, f"{name}=../outside/made{back}", "c" + name)
                        self.assertEqual(seen["swapped"], 1)
                        self.assertEqual((output, seen["left"]), (text, 0))
                        self.assertEqual(outside(root), {"secret": b"secret\n"})

    def test_a_listing_starts_again_when_an_entry_goes_away(self):
        for backend in BACKENDS:
            for times, text in (("3", "dinner\nlup\n\n"), ("15", "dinner\nlup\n\n"), ("16", "Failure.ReadFailed\n")):
                with self.subTest(backend=backend, times=times):
                    output, seen = self.probe(backend, self.tree(), times, "lsub")
                    self.assertEqual((output, seen["left"]), (text, 0))

    def test_one_call_lists_a_large_directory(self):
        root = self.tree()
        names = [f"{i:05}" for i in range(3000)]
        for name in names:
            (root / "empty" / name).touch()
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                output, seen = self.probe(backend, root, "", "lempty", "lsub")
                self.assertEqual(output, "".join(f"f{name}\n" for name in names) + "\ndinner\nlup\n\n")
                # Two that fill and one that holds all, then that size at once; and two for sub.
                self.assertEqual(seen["listings"], 6)

    def test_a_listing_without_memory_to_grow(self):
        root = self.tree()
        names = [f"{i:03}" + "n" * 100 for i in range(150)]
        for name in names:
            (root / "empty" / name).touch()
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                out = Path(self.scratch.name) / f"{backend}-limited"
                result = build(FIXTURE, out, "--target", "wasm", "--wasi", "--wasm-backend", backend, "--memory-limit", "60KiB")
                self.assertEqual(result.returncode, 0, result.stderr)
                for command in (wasi_command(out / "module.wasm", ["lempty"], folder=root), node_command(out / "module.wasm", ["lempty"], root)):
                    self.assertEqual(self.answers(command, root, 1), "".join(f"f{name}\n" for name in names) + "\n")

    def test_a_long_listing_crosses_the_buffer(self):
        root = self.tree()
        names = [f"{i:03}" + "n" * (i * 7 % 240) for i in range(150)]
        for name in names:
            (root / "empty" / name).write_text("")
        expected = "".join(f"f{name}\n" for name in names) + "\n"
        for backend in BACKENDS:
            for command in (wasi_command(self.built[backend], ["lempty"], folder=root),
                            node_command(self.built[backend], ["lempty"], root)):
                with self.subTest(backend=backend, host=command[0]):
                    self.assertEqual(self.answers(command, root, 1), expected)

    def test_the_directory_and_error_fixtures_agree_with_native(self):
        moved = {"read failure": "PermissionDenied", "load failure": "PermissionDenied", "write failure": "PermissionDenied"}
        wanted = [line if line.rsplit(" ", 1)[0] not in moved else line.rsplit(" ", 1)[0] + " " + moved[line.rsplit(" ", 1)[0]]
                  for line in test_file_errors.EXPECTED]
        for backend in BACKENDS:
            with self.subTest(backend=backend), tempfile.TemporaryDirectory() as folder:
                options = ("--target", "wasm", "--wasi", "--wasm-backend", backend)
                self.assertEqual(build(test_dir_capabilities.FIXTURE, Path(folder) / "dir", *options).returncode, 0)
                self.assertEqual(build(test_file_errors.FIXTURE, Path(folder) / "causes", *options).returncode, 0)
                root = test_dir_capabilities.build_tree(folder)
                run = subprocess.run(wasi_command(Path(folder) / "dir/module.wasm", folder=root), stdin=subprocess.DEVNULL,
                                     capture_output=True, timeout=60)
                self.assertEqual((run.returncode, run.stdout), (0, test_dir_capabilities.EXPECTED), run.stderr.decode())
                tree = Path(folder) / "tree"
                tree.mkdir()
                test_file_errors.build_tree(tree)
                run = subprocess.run(wasi_command(Path(folder) / "causes/module.wasm", folder=tree), input=b"42",
                                     capture_output=True, timeout=60)
                (tree / "closed").chmod(0o700)
                self.assertEqual(run.returncode, 0, run.stderr.decode())
                lines = test_file_errors.causes(run.stdout.decode())
                shown = [(a, b) for a, b in zip(lines, [*wanted, "number: 42"], strict=True) if not PRIVILEGED or "denied" not in b]
                self.assertEqual([a for a, _ in shown], [b for _, b in shown])


if __name__ == "__main__":
    unittest.main()
