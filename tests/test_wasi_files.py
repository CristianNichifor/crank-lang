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

from check_wasi import wasi_command as reference_command  # noqa: E402
from crank_lang.backends.shared.wasi_target import WASI_MODULE, wasm_imports  # noqa: E402
from tests import test_dir_capabilities  # noqa: E402

if os.name != "nt":
    from tests import test_dir_changes, test_file_errors  # POSIX resource limits and devices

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
    "o": "NotFound", "osub/inner": "fdeep.txt", "o./sub/": "dinner\nlup", "oempty": "", "oplain.txt": "NotDirectory", "oclosed": "PermissionDenied",
    "cplain.txt": "new", "cmade": "new", "cmade ": "new", "nmade": "AlreadyExists", "nloop": "AlreadyExists", "nfresh": "new",
    "nsecret": "AlreadyExists", "csub": "IsDirectory", "cmissing/x": "NotFound", "cclosed/x": "PermissionDenied",
    "cdenied": "PermissionDenied", "cplain.txt/x": "NotDirectory", "cloop": "SymbolicLink",
    "lempty": "", "lsub": "dinner\nlup", "lmissing": "NotFound", "lclosed": "PermissionDenied",
    "csub/made": "new", "nsub/fresh": "new", "csub/inner/made": "new", "csub/inner/deep.txt": "new", "nsub/inner/made": "AlreadyExists",
    "c../x": "PathEscapes", "n/tmp/x": "PathEscapes", "cnone/": "InvalidSegment", "n.": "InvalidSegment",
    "csecret": "SymbolicLink", "cout/made": "SymbolicLink", "nout/made": "SymbolicLink",
}
# Under --wasi a path of the host is one in a directory that the host gave, and no link is followed (SPEC.md, "Files under --wasi").
REFUSED = {
    "r..": "NotGranted", "rsub/../plain.txt": "NotGranted", "r../outside/secret": "NotGranted", "r/etc/passwd": "NotGranted",
    "o..": "NotGranted", "o/etc": "NotGranted", "oout": "SymbolicLink", "rout/secret": "SymbolicLink", "rsecret": "SymbolicLink",
    "rsub/up/secret": "SymbolicLink",
}
# Which failure a change names that is none of the others.
STOPPED = {"k": "Create", "x": "Delete", "m": "Rename"}
PRIVILEGED = os.name != "nt" and os.geteuid() == 0  # root passes every permission check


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


def wasi_command(module, args=(), folder=None, guest="."):
    # Windows CI installs Wasmtime outside site-packages. Load that wheel in
    # the isolated runner only, without changing the compiler's import path.
    return reference_command(module, args, folder=folder, guest=guest, bindings=os.environ.get("CRANK_WASMTIME_BINDINGS"))


def node_command(module, args, root):
    return ["node", str(ROOT / "tools/wasi-run.mjs"), f"--dir={root}::.", str(module), *args]


def missing_listing(command):
    # uvwasi compiles out fd_readdir on Windows (HOST-ABI.md).
    return os.name == "nt" and command[0] == "node"


class WasiFileTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.scratch.cleanup)
        cls.built = {}
        wasm = {b: ("--target", "wasm", "--wasi", "--wasm-backend", b) for b in BACKENDS}
        for name, fixture, *extra in (("native", FIXTURE), *((b, FIXTURE, *wasm[b]) for b in BACKENDS),
                                      *((b + "-reads", test_dir_capabilities.WALK, *wasm[b]) for b in BACKENDS)):
            result = build(fixture, Path(cls.scratch.name) / name, *extra)
            assert result.returncode == 0, result.stderr
            cls.built[name] = Path(cls.scratch.name) / name / ("module.wasm" if extra else "program.exe" if os.name == "nt" else "program")

    def tree(self, *, portable=False):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        if portable or os.name == "nt":
            return test_dir_capabilities.portable_tree(folder.name)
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

    def test_portable_reads_changes_and_escape_refusals(self):
        requests = {"rplain.txt": "plain", "fsub/inner/deep.txt": "deep",
                    "lempty": "", "lsub": "dinner", "csub/made": "new",
                    "nsub/made": "AlreadyExists", "msub/made>moved": "",
                    "fmoved": "new", "xmoved": "", "f../outside/secret": "PathEscapes",
                    "c../outside/secret": "PathEscapes"}
        root = self.tree(portable=True)
        self.assertEqual(self.answers([self.built["native"], *requests], root, len(requests)), self.expect(requests))
        self.assertEqual(outside(root), {"secret": b"secret\n"})
        cases = {**requests, "r../outside/secret": "NotGranted", "rsub/../plain.txt": "NotGranted"}
        for backend in BACKENDS:
            for host in (wasi_command, node_command):
                with self.subTest(backend=backend, host=host.__name__):
                    root = self.tree(portable=True)
                    command = host(self.built[backend], cases, root)
                    expected = {**cases, "lempty": "Unavailable", "lsub": "Unavailable"} if missing_listing(command) else cases
                    self.assertEqual(self.answers(command, root, len(cases)), self.expect(expected))
                    self.assertEqual(outside(root), {"secret": b"secret\n"})

    @unittest.skipIf(os.name == "nt", "requires POSIX FIFO, permission bits and symbolic links")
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

    @unittest.skipIf(os.name == "nt", "requires POSIX FIFO and symbolic links")
    def test_changes_match_native(self):
        for backend in BACKENDS:
            for host, command in (("reference", lambda m, c, r: wasi_command(m, c, folder=r)), ("node", node_command)):
                with self.subTest(backend=backend, host=host):
                    root = self.tree()
                    before = outside(root)
                    requests = [request for request, _ in test_dir_changes.CHANGES]
                    answers = self.answers(command(self.built[backend], requests, root), root, len(requests))
                    # Wasmtime syncs no directory, and says so when asked for that alone.
                    wasmtime = host == "reference" and command("module", [], root)[0] != "node"
                    wanted = [(request, "SyncUnsupported" if request == "s" and wasmtime else text)
                              for request, text in test_dir_changes.CHANGES]
                    self.assertEqual(answers, test_dir_changes.shown(wanted))
                    self.assertEqual(outside(root), before)

    @unittest.skipIf(os.name == "nt", "requires POSIX symbolic link metadata")
    def test_posix_delete_errors_keep_directory_and_permission_failures_distinct(self):
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                root = self.tree()
                cases = {"xsub": "IsDirectory", "xmissing": "PermissionDenied", "xplain.txt": "PermissionDenied",
                         "xout": "PermissionDenied", "xsub/inner": "IsDirectory",
                         "zsub": "NotEmpty", "mempty>sub": "NotEmpty", "ksub": "AlreadyExists"}
                output, seen = self.probe(backend, root, "posix-delete", *cases)
                self.assertEqual(output, self.expect(cases))
                self.assertEqual(seen["left"], 0)
                self.assertIn(["inner", 0], seen["lookups"])
                self.assertTrue(all(not follow for _, follow in seen["lookups"]))
                self.assertTrue((root / "out").is_symlink())
                self.assertEqual(outside(root), {"secret": b"secret\n"})

    def test_only_the_directory_given_as_the_working_one_is_used(self):
        plain, missing = "plain\n\n", "Failure.Unavailable\n"
        for backend in BACKENDS:
            for guest, answers in (("/", [plain, plain, plain, "Failure.NotFound\n"]),
                                   ("data", ["Failure.NotGranted\n", "Failure.NotGranted\n", missing, plain]),
                                   ("/data", ["Failure.NotGranted\n", "Failure.NotGranted\n", missing, "Failure.NotGranted\n"]),
                                   (None, ["Failure.NotGranted\n", "Failure.NotGranted\n", missing, "Failure.NotGranted\n"])):
                with self.subTest(backend=backend, guest=guest):
                    root = self.tree()
                    command = wasi_command(self.built[backend], ["rplain.txt", "r/plain.txt", "fplain.txt", "rdata/plain.txt"],
                                           **({"folder": root, "guest": guest} if guest else {}))
                    self.assertEqual(self.answers(command, root, 4), "".join(answers))

    def test_a_host_path_is_in_the_longest_directory_that_holds_it(self):
        cases = {"r/data/plain.txt": "plain", "r/data//./plain.txt": "plain", "o/data/sub/inner": "fdeep.txt", "o/data/": "", "r/datax/plain.txt": "NotGranted",
                 "r/dat": "NotGranted", "r/data/../data/plain.txt": "NotGranted", "r/": "NotGranted", "fplain.txt": "Unavailable"}
        for backend in BACKENDS:
            for guest, given in (("/data", cases), ("../data/", {request.replace("/data", "../data", 1): text for request, text in cases.items()})):
                with self.subTest(backend=backend, guest=guest):
                    root = self.tree()
                    given = {request: text for request, text in given.items() if not request.endswith("data/")}
                    given.pop("r/", None)
                    command = wasi_command(self.built[backend], list(given), folder=root, guest=guest)
                    if missing_listing(command):
                        given = {k: "Unavailable" if k.startswith("o") else v for k, v in given.items()}
                    self.assertEqual(self.answers(command, root, len(given)), self.expect(given))

    def probe(self, module, root, swap, *cases, status=0):
        run = subprocess.run(["node", str(PROBE), str(self.built[module]), str(root), swap, *cases],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, status, run.stderr)
        return run.stdout, json.loads(next(line for line in run.stderr.splitlines() if line.startswith("{")))  # node:wasi warns too

    def test_every_handle_is_closed_and_asks_for_the_rights_it_uses(self):
        writes = 1 << 4 | 1 << 6 | 1 << 8 | 1 << 9 | 1 << 10 | 1 << 16 | 1 << 17 | 1 << 19 | 1 << 22 | 1 << 25 | 1 << 26
        changes = (["cmade", "fmade", "nnew", "fnew", "mmade>other", "xother", "kchild", "zchild"]
                   if os.name == "nt" else [request for request, _ in test_dir_changes.CHANGES])
        for backend in BACKENDS:
            for module, cases in ((backend, [*SHARED, *REFUSED]), (backend, changes), (backend + "-reads", [])):
                with self.subTest(module=module, changes=cases is changes):
                    root = self.tree()
                    refused = not cases and os.name == "nt"
                    output, seen = self.probe(module, root, "", *cases, status=int(refused))
                    self.assertEqual(seen["left"], 0)
                    if refused:
                        self.assertEqual(output, "the host gives the program no file access\n")
                        self.assertEqual((len(seen["opened"]), seen["listings"]), (1, 1))
                        command = wasi_command(self.built[module], folder=root)
                        if not missing_listing(command):
                            walk = "a\nplain.txt\nsub/inner/deep.txt\nend\n"
                            self.assertEqual(self.answers(command, root, 0), walk * 2)
                    else:
                        self.assertGreater(len(seen["opened"]), 3)
                    for request in seen["opened"]:
                        self.assertEqual(request["follow"], 0)
                        self.assertNotIn("/", request["name"])
                        self.assertNotEqual(request["name"], "..")
                        if not cases:
                            self.assertEqual((int(request["rights"]) | int(request["inheriting"])) & writes, 0, request)
            names = {name for _, name in wasm_imports(self.built[backend + "-reads"].read_bytes())}
            self.assertEqual(names & {"path_rename", "path_unlink_file", "path_remove_directory", "path_create_directory", "fd_sync",
                                      "fd_filestat_set_size"}, set())

    @unittest.skipIf(os.name == "nt", "requires POSIX file and directory symlink replacement during open")
    def test_a_link_swapped_in_never_gives_what_is_outside(self):
        # node:wasi follows a link it is told not to follow, so only the check after the open stops it.
        # A file that is back by then is another one than was opened, so the module looks again.
        cases = [("rplain.txt", "plain.txt", "../outside/secret", "plain"), ("fplain.txt", "plain.txt", "../outside/secret", "plain"),
                 ("cplain.txt", "plain.txt", "../outside/secret", "new"), ("dsub/inner", "sub", "../outside", "deep"),
                 ("lsub", "sub", "../outside", "dinner\nlup"), ("rsub/inner/deep.txt", "sub", "../outside", "deep"),
                 ("csub/secret", "sub", "../outside", "new"), ("nsub/made", "sub", "../outside", "new"), ("psub/secret", "sub", "../outside", "next"),
                 ("ksub/made", "sub", "../outside", ""), ("xsub/up", "sub", "../outside", ""), ("msub/up>secret", "sub", "../outside", ""),
                 ("mplain.txt>sub/secret", "sub", "../outside", "")]
        for backend in BACKENDS:
            for case, name, target, answer in cases:
                for back, text, times in (("", "Failure.SymbolicLink\n", 1), ("!15", answer + ("\n\n" if answer else "\n"), 15),
                                          ("!16", f"Failure.{STOPPED.get(case[0], 'Open')}Failed\n", 16)):
                    with self.subTest(backend=backend, case=case, back=back):
                        root = self.tree()
                        output, seen = self.probe(backend, root, f"{name}={target}{back}", case)
                        self.assertEqual((output, seen["left"], seen["swapped"]), (text, 0, times))
                        self.assertEqual(outside(root), {"secret": b"secret\n"})

    @unittest.skipIf(os.name == "nt", "requires POSIX symbolic link creation during open")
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

    def test_listing_errors_retain_the_host_cause(self):
        for backend in BACKENDS:
            for cause, error in ((52, "Unavailable"), (58, "Unavailable"), (2, "PermissionDenied"),
                                 (63, "PermissionDenied"), (69, "PermissionDenied"), (76, "PermissionDenied"),
                                 (29, "ReadFailed")):
                with self.subTest(backend=backend, cause=cause):
                    output, seen = self.probe(backend, self.tree(), f"errno:{cause}", "lsub")
                    self.assertEqual((output, seen["listings"], seen["left"]), (f"Failure.{error}\n", 1, 0))

    def test_a_listing_starts_again_when_an_entry_goes_away(self):
        listing = "Failure.Unavailable\n" if os.name == "nt" else "dinner\nlup\n\n"
        for backend in BACKENDS:
            for times, text in (("3", listing), ("15", listing), ("16", "Failure.ReadFailed\n")):
                with self.subTest(backend=backend, times=times):
                    output, seen = self.probe(backend, self.tree(), times, "lsub")
                    self.assertEqual((output, seen["left"]), (text, 0))
                    self.assertEqual(seen["listings"], min(16, int(times)) + (0 if times == "16" else 1 if os.name == "nt" else 2))

    @unittest.skipIf(os.name == "nt", "requires Linux renameat2")
    def test_names_that_become_links_lead_nowhere(self):
        # node:wasi opens a directory again by its path, so only Wasmtime holds here (HOST-ABI.md).
        if wasi_command("module")[0] == "node": self.skipTest("needs Wasmtime")
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                test_dir_changes.race(self, lambda requests, root: wasi_command(self.built[backend], requests, folder=root), 10)

    def test_one_call_lists_a_large_directory(self):
        root = self.tree()
        names = [f"{i:05}" for i in range(3000)]
        for name in names:
            (root / "empty" / name).touch()
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                output, seen = self.probe(backend, root, "", "lempty", "lsub")
                listing = "dinner\n\n" if os.name == "nt" else "dinner\nlup\n\n"
                expected = "".join(f"f{name}\n" for name in names) + "\n" + listing
                if os.name == "nt":
                    self.assertEqual((output, seen["listings"]), ("Failure.Unavailable\n" * 2, 2))
                    command = wasi_command(self.built[backend], ["lempty", "lsub"], folder=root)
                    if not missing_listing(command):
                        self.assertEqual(self.answers(command, root, 2), expected)
                else:
                    self.assertEqual(output, expected)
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
                    expected = "".join(f"f{name}\n" for name in names) + "\n"
                    self.assertEqual(self.answers(command, root, 1), "Failure.Unavailable\n" if missing_listing(command) else expected)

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
                    self.assertEqual(self.answers(command, root, 1), "Failure.Unavailable\n" if missing_listing(command) else expected)

    @unittest.skipIf(os.name == "nt", "requires POSIX FIFO and device files")
    def test_the_directory_and_error_fixtures_agree_with_native(self):
        moved = {"read failure": "NotGranted", "load failure": "NotGranted", "create over device": "NotGranted"}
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
