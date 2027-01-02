"""crank.lock: crank lock, lock --check, E802 on read, --unlocked, and [package] allow-unsafe (E800, E805)."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.frontend import lockfile
from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path

WRAP = 'pub fn width() -> i32 { return 3 }\n'
MAIN = 'import "shared:text/wrap"\nfn main() { print(wrap.width()) }\n'
RAW = 'import "base:ptr"\npub fn peek() -> i32 {\nlet x: i32 = 1\nunsafe { return ptr.read(ptr.of(ref x)) }\n}\n'
FOREIGN = 'extern "C" fn c_work() -> i32;\npub fn idle() {}\n'
PACKAGE = '[package]\nname = "demo"\n'
ROOTS = '[collections]\nshared = "../shared"\nother = "../other"\n'


class LockCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(lockfile.set_unlocked, False)
        self.top = Path(folder.name).resolve()
        self.app = self.top / "app"
        self.write("app/crank.toml", PACKAGE + ROOTS)
        self.write("shared/text/wrap.crk", WRAP)
        self.write("other/idle.crk", "pub fn idle() {}\n")
        self.write("app/main.crk", MAIN)
        self.lock = self.app / "crank.lock"

    def write(self, name, text):
        path = self.top / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def run_lock(self, *, check=False):
        lines = []
        return lockfile.lock_command(self.app, check=check, out=lines.append), "\n".join(lines)

    def fault(self, name="app/main.crk"):
        with self.assertRaises(Fault) as caught: compile_path(self.top / name)
        return caught.exception.diagnostic


class LockFileTests(LockCase):
    def test_cross_volume_roots_keep_pins_without_absolute_paths(self):
        from pathlib import PureWindowsPath
        from unittest.mock import patch
        project = PureWindowsPath("C:/project")
        for root in ("D:/shared", "//server/share/shared"):
            self.assertIsNone(lockfile.relative_root(PureWindowsPath(root), project))
        with patch("os.path.relpath", side_effect=ValueError("different mounts")):
            self.assertIsNone(lockfile.relative_root(self.top / "shared", self.app))
        with patch.object(lockfile, "relative_root", return_value=None):
            self.assertEqual(self.run_lock()[0], 0)
            self.assertEqual(self.run_lock(check=True)[0], 0)
        self.assertNotIn("path =", self.lock.read_text())
        compile_path(self.app / "main.crk")
        self.write("shared/text/wrap.crk", WRAP + "// changed\n")
        self.assertEqual(self.fault().code, "E802")

    def test_incomplete_root_scan_preserves_existing_pins(self):
        import os
        from unittest.mock import patch
        self.assertEqual(self.run_lock()[0], 0)
        original = self.lock.read_bytes()
        denied = self.top / "shared/text"
        scandir = os.scandir

        def scan(folder):
            if Path(folder) == denied:
                raise PermissionError(f"cannot scan {denied}")
            return scandir(folder)

        with patch("os.scandir", side_effect=scan):
            for check in (True, False):
                with self.subTest(check=check):
                    status, message = self.run_lock(check=check)
                    self.assertEqual(status, 2)
                    self.assertIn(str(denied), message)
                    self.assertEqual(self.lock.read_bytes(), original)

    def test_scan_prunes_project_and_hidden_directories_before_descent(self):
        import os
        from unittest.mock import patch
        hidden = self.top / ".metadata"
        hidden.mkdir()
        scandir = os.scandir

        def scan(folder):
            self.assertNotIn(Path(folder), (hidden, self.app))
            return scandir(folder)

        with patch("os.scandir", side_effect=scan):
            files = lockfile.root_files(self.top, self.app)
        self.assertEqual(sorted(files), ["other/idle.crk", "shared/text/wrap.crk"])

    def test_lock_does_not_consume_a_preexisting_temporary_file(self):
        other = self.write("app/crank.lock.tmp", "unrelated")
        self.assertEqual(self.run_lock()[0], 0)
        self.assertEqual(other.read_text(), "unrelated")
        self.assertEqual(self.run_lock(check=True)[0], 0)

    def test_failed_replace_reports_error_and_cleans_up(self):
        from unittest.mock import patch
        self.assertEqual(self.run_lock()[0], 0)
        original = self.lock.read_bytes()
        before = set(self.app.iterdir())
        self.write("shared/text/wrap.crk", WRAP + "// changed\n")
        with patch("os.replace", side_effect=PermissionError("destination busy")):
            status, message = self.run_lock()
        self.assertEqual(status, 2)
        self.assertIn("destination busy", message)
        self.assertEqual(self.lock.read_bytes(), original)
        self.assertEqual(set(self.app.iterdir()), before)

    def test_lock_round_trips_del_in_source_names_and_origin_notes(self):
        self.assertEqual(self.run_lock()[0], 0)
        self.lock.write_bytes(self.lock.read_bytes().replace(
            b'path = "../shared"', b'path = "../shared"\norigin = "release\\u007farchive"'))
        filename = "notes\x7f.crk"
        self.write(f"shared/{filename}", "")
        self.assertEqual(self.run_lock(check=True)[0], 1)
        self.assertEqual(self.run_lock()[0], 0)
        self.assertNotIn(b"\x7f", self.lock.read_bytes())
        shared = lockfile.read_lock(self.lock)["shared"]
        self.assertIn(filename, shared["files"])
        self.assertEqual(shared["origin"], "release\x7farchive")
        self.assertEqual(self.run_lock(check=True)[0], 0)
        compile_path(self.app / "main.crk")

    def test_unencodable_root_hint_keeps_pins_without_a_path(self):
        from unittest.mock import patch
        self.assertEqual(self.run_lock()[0], 0)
        # Simulate a filesystem path decoded with surrogateescape on POSIX.
        with patch("os.path.relpath", return_value="../bad\udcff"):
            self.assertEqual(self.run_lock(check=True)[0], 1)
            self.assertEqual(self.run_lock()[0], 0)
            self.assertEqual(self.run_lock(check=True)[0], 0)
        self.assertIsNone(lockfile.read_lock(self.lock)["shared"]["path"])
        compile_path(self.app / "main.crk")
        self.write("shared/text/wrap.crk", WRAP + "// changed\n")
        self.assertEqual(self.fault().code, "E802")

    def test_lock_is_sorted_and_stable(self):
        self.write("shared/a.crk", "pub fn a() {}\n")
        self.assertEqual(self.run_lock()[0], 0)
        first = self.lock.read_bytes()
        self.assertNotIn(b"\r", first)
        self.assertTrue(first.startswith(lockfile.HEADER.encode() + b"\nlock = 1\ncompiler = "))
        text = first.decode()
        self.assertLess(text.index('name = "other"'), text.index('name = "shared"'))
        self.assertLess(text.index('"a.crk"'), text.index('"text/wrap.crk"'))
        self.assertIn('path = "../shared"', text)
        self.lock.unlink()
        self.assertEqual(self.run_lock()[0], 0)
        self.assertEqual(self.lock.read_bytes(), first)

    def test_lock_records_digest_and_tree(self):
        wrap = self.top / "shared/text/wrap.crk"
        for newline in ("\n", "\r\n"):
            with self.subTest(newline=newline):
                contents = WRAP.replace("\n", newline).encode()
                wrap.write_bytes(contents)
                self.assertEqual(self.run_lock()[0], 0)
                roots = lockfile.read_lock(self.lock)
                expected = {"text/wrap.crk": lockfile.bytes_digest(contents)}
                self.assertEqual(roots["shared"]["files"], expected)
                self.assertEqual(roots["shared"]["tree"], lockfile.tree_digest(expected))
                self.assertNotIn("project", roots)

    def test_hidden_folders_and_other_files_are_not_pinned(self):
        self.write("shared/.git/x.crk", "x")
        self.write("shared/notes.txt", "x")
        self.run_lock()
        self.assertEqual(list(lockfile.read_lock(self.lock)["shared"]["files"]), ["text/wrap.crk"])

    def test_lock_pins_mixed_case_source_suffixes_with_their_exact_paths(self):
        path = self.write("shared/text/Notes.CrK", WRAP)
        self.assertEqual(self.run_lock()[0], 0)
        original_lock = self.lock.read_bytes()
        old_digest = lockfile.bytes_digest(path.read_bytes())
        shared = lockfile.read_lock(self.lock)["shared"]
        self.assertEqual(shared["files"]["text/Notes.CrK"], old_digest)
        self.assertEqual(shared["tree"], lockfile.tree_digest(shared["files"]))
        self.assertEqual(self.run_lock(check=True)[0], 0)

        path.write_bytes(path.read_bytes() + b"// changed\n")
        new_digest = lockfile.bytes_digest(path.read_bytes())
        status, message = self.run_lock(check=True)
        self.assertEqual(status, 1)
        self.assertIn(f"shared:text/Notes.CrK: lock has {old_digest}, disk has {new_digest}", message)
        self.assertEqual(self.lock.read_bytes(), original_lock)

    def test_check_passes_after_lock_and_writes_nothing(self):
        self.assertEqual(self.run_lock(check=True)[0], 1)
        self.assertFalse(self.lock.exists())
        self.run_lock()
        before = self.lock.read_bytes()
        self.assertEqual(self.run_lock(check=True)[0], 0)
        self.assertEqual(self.lock.read_bytes(), before)

    def test_check_names_a_changed_added_and_removed_file(self):
        self.write("other/gone.crk", "pub fn gone() {}\n")
        wrap = self.top / "shared/text/wrap.crk"
        original_digest = lockfile.bytes_digest(wrap.read_bytes())
        self.run_lock()
        before = self.lock.read_bytes()
        self.write("shared/text/wrap.crk", WRAP.replace("return 3", "return 4"))
        self.write("shared/new.crk", "pub fn new() {}\n")
        (self.top / "other/gone.crk").unlink()
        status, text = self.run_lock(check=True)
        self.assertEqual(status, 1)
        self.assertIn(f"shared:text/wrap.crk: lock has {original_digest}, disk has {lockfile.bytes_digest(wrap.read_bytes())}", text)
        self.assertIn("shared:new.crk: on disk, not in the lock", text)
        self.assertIn("other:gone.crk: in the lock, not on disk", text)
        self.assertEqual(self.lock.read_bytes(), before)

    def test_check_reads_the_existing_lock_once(self):
        from unittest.mock import patch

        self.run_lock()
        read = Path.read_bytes
        with patch.object(Path, "read_bytes", autospec=True, side_effect=read) as reads:
            self.assertEqual(self.run_lock(check=True)[0], 0)
        self.assertEqual(sum(call.args[0] == self.lock for call in reads.call_args_list), 1)
        self.assertEqual(lockfile.read_lock_text(self.lock.read_text()), lockfile.read_lock(self.lock))

    def test_check_explains_stale_compiler_and_tree_even_with_file_changes(self):
        self.run_lock()
        compiler = lockfile.compiler_identity()
        tree = lockfile.read_lock(self.lock)["shared"]["tree"]
        stale = self.lock.read_bytes().replace(compiler.encode(), b"old compiler").replace(tree.encode(), b"old tree")
        self.lock.write_bytes(stale)
        self.write("other/new.crk", WRAP)
        status, text = self.run_lock(check=True)
        self.assertEqual(status, 1)
        self.assertIn(f"compiler: lock has old compiler, current is {compiler}", text)
        self.assertIn(f"root shared: lock has tree old tree, disk has {tree}", text)
        self.assertIn("other:new.crk: on disk, not in the lock", text)
        self.assertEqual(self.lock.read_bytes(), stale)

    def test_check_distinguishes_missing_digests_from_layout_changes(self):
        self.run_lock()
        full = self.lock.read_bytes()
        self.lock.write_bytes(b"".join(line for line in full.splitlines(True)
                                       if not line.startswith((b"compiler =", b"tree ="))))
        status, text = self.run_lock(check=True)
        self.assertEqual(status, 1)
        self.assertIn("compiler: missing from lock", text)
        self.assertIn("root shared: tree missing from lock", text)
        self.lock.write_bytes(full + b"\n")
        status, text = self.run_lock(check=True)
        self.assertEqual(status, 1)
        self.assertIn("the header or the layout differs", text)

    def test_check_refuses_a_lock_that_does_not_parse(self):
        self.lock.write_text("lock = 2\n")
        self.assertEqual(self.run_lock(check=True)[0], 2)

    def test_malformed_root_entries_are_rejected_on_check_and_read(self):
        digest = lockfile.bytes_digest((self.top / "shared/text/wrap.crk").read_bytes())
        duplicate = f'''lock = 1
[[root]]
name = "shared"
files = [["text/wrap.crk", "sha256:wrong"], ["text/wrap.crk", "{digest}"]]
'''
        for text, message in (("lock = 1\nroot = 42\n", "root must be an array of tables"),
                              ("lock = 1\nroot = {}\n", "root must be an array of tables"),
                              (duplicate, "root shared lists text/wrap.crk twice")):
            with self.subTest(text=text):
                original = text.encode("utf-8")
                self.lock.write_bytes(original)
                status, output = self.run_lock(check=True)
                self.assertEqual(status, 2)
                self.assertIn(message, output)
                found = self.fault()
                self.assertEqual(found.code, "E802")
                self.assertIn(message, found.message)
                self.assertEqual(self.lock.read_bytes(), original)
                self.assertEqual(self.run_lock()[0], 0)
                self.assertEqual(self.run_lock(check=True)[0], 0)
                compile_path(self.app / "main.crk")

    def test_malformed_field_types_are_rejected_on_check_and_read(self):
        self.assertEqual(self.run_lock()[0], 0)
        original = self.lock.read_text()
        compiler = next(line for line in original.splitlines() if line.startswith("compiler = "))
        tree = next(line for line in original.splitlines() if line.startswith("tree = "))
        cases = (
            (original.replace("lock = 1", "lock = true"), "lock = 1 is the only format"),
            (original.replace("lock = 1", "lock = 1.0"), "lock = 1 is the only format"),
            (original.replace(compiler, "compiler = {}"), "compiler must be a string"),
            (original.replace('path = "../shared"', 'path = 42'), "root shared path must be a string"),
            (original.replace(tree, "tree = true"), "root other tree must be a string"),
            (original.replace('path = "../shared"', 'path = "../shared"\norigin = 2026-12-18'),
             "root shared origin must be a string"),
        )
        for text, message in cases:
            with self.subTest(message=message):
                malformed = text.encode("utf-8")
                self.lock.write_bytes(malformed)
                status, output = self.run_lock(check=True)
                self.assertEqual(status, 2)
                self.assertIn(message, output)
                found = self.fault()
                self.assertEqual(found.code, "E802")
                self.assertIn(message, found.message)
                self.assertEqual(self.lock.read_bytes(), malformed)
                self.assertEqual(self.run_lock()[0], 0)
                self.assertEqual(self.lock.read_text(), original)
                self.assertEqual(self.run_lock(check=True)[0], 0)

    def test_file_keys_are_portable_relative_source_paths(self):
        import json
        self.assertEqual(self.run_lock()[0], 0)
        original = self.lock.read_bytes()
        for key in ("", "x", "/wrap.crk", "../other/idle.crk", "C:/wrap.crk", "text/C:wrap.crk",
                    r"text\wrap.crk", r"\\server\share\wrap.crk", "text//wrap.crk", "./wrap.crk",
                    "a/../wrap.crk", "a/.hidden/x.crk", "a\x00.crk", "a\n.crk", "a\t.crk"):
            with self.subTest(key=key):
                malformed = original.replace(b'"text/wrap.crk"', json.dumps(key).encode())
                self.lock.write_bytes(malformed)
                status, output = self.run_lock(check=True)
                self.assertEqual(status, 2)
                self.assertIn("root shared: invalid root-relative file path", output)
                found = self.fault()
                self.assertEqual(found.code, "E802")
                self.assertIn(repr(key), found.message)
                self.assertEqual(self.lock.read_bytes(), malformed)

    def test_writer_refuses_a_nonportable_key_before_replacing_a_lock(self):
        from unittest.mock import patch
        self.assertEqual(self.run_lock()[0], 0)
        original = self.lock.read_bytes()
        with patch.object(Path, "as_posix", return_value="text/bad:wrap.crk"):
            status, message = self.run_lock()
        self.assertEqual(status, 2)
        self.assertIn("invalid root-relative file path", message)
        self.assertEqual(self.lock.read_bytes(), original)

    def test_file_digest_syntax_is_checked_even_for_an_unreached_file(self):
        self.assertEqual(self.run_lock()[0], 0)
        original = self.lock.read_bytes()
        digest = lockfile.read_lock(self.lock)["other"]["files"]["idle.crk"].encode()
        for bad in (digest.upper(), digest[:-1], digest + b"0", b"sha256:" + b"g" * 64):
            with self.subTest(bad=bad):
                self.lock.write_bytes(original.replace(digest, bad))
                found = self.fault()
                self.assertEqual(found.code, "E802")
                self.assertIn("other:idle.crk needs a lowercase SHA-256 digest", found.message)
                self.assertEqual(self.run_lock(check=True)[0], 2)

    def test_tree_must_match_the_locked_inventory_before_reuse(self):
        self.assertEqual(self.run_lock()[0], 0)
        entry = self.app / "main.crk"
        before = lockfile.config_identity(entry)
        tree = lockfile.read_lock(self.lock)["shared"]["tree"]
        wrong = "sha256:" + "0" * 64
        stale = self.lock.read_bytes().replace(tree.encode(), wrong.encode())
        self.lock.write_bytes(stale)
        self.assertNotEqual(lockfile.config_identity(entry), before)
        with self.assertRaisesRegex(lockfile.LockError, "root shared tree differs"):
            lockfile.read_lock_text(stale.decode())
        found = self.fault()
        self.assertEqual(found.code, "E802")
        for part in ("root shared tree differs", wrong, tree):
            self.assertIn(part, found.message)
        self.assertEqual(self.run_lock(check=True)[0], 1)
        self.assertEqual(self.lock.read_bytes(), stale)
        lockfile.set_unlocked(True)
        compile_path(entry)

    def test_origin_is_copied_from_the_previous_lock(self):
        self.run_lock()
        self.lock.write_text(self.lock.read_text().replace('path = "../shared"', 'path = "../shared"\norigin = "https://git.example/shared#3ddf8b8"'))
        self.assertEqual(self.run_lock()[0], 0)
        self.assertEqual(lockfile.read_lock(self.lock)["shared"]["origin"], "https://git.example/shared#3ddf8b8")
        self.assertEqual(self.run_lock(check=True)[0], 0)


class VerifyOnReadTests(LockCase):
    def test_locked_program_compiles(self):
        self.run_lock()
        compile_path(self.app / "main.crk")

    def test_relocated_checkout_keeps_the_lock_and_verifies_imports(self):
        from shutil import copytree

        self.assertEqual(self.run_lock()[0], 0)
        original = self.lock.read_bytes()
        moved = self.top / "moved"
        for folder in ("app", "other", "shared"):
            copytree(self.top / folder, moved / folder)
        app = moved / "app"
        entry = app / "main.crk"
        lock = app / "crank.lock"
        self.assertEqual(lockfile.lock_command(app, check=True, out=lambda line: None), 0)
        _, _, diagnostics, _ = compile_path(entry)
        self.assertEqual(diagnostics, [])

        wrap = moved / "shared/text/wrap.crk"
        wrap.write_bytes(wrap.read_bytes() + b"// changed\n")
        with self.assertRaises(Fault) as caught:
            compile_path(entry)
        diagnostic = caught.exception.diagnostic
        self.assertEqual(diagnostic.code, "E802")
        self.assertIn(str(wrap), diagnostic.message)
        self.assertEqual(lock.read_bytes(), original)

    def test_cli_mirror_must_match_its_own_root_even_with_an_identical_file_key(self):
        from shutil import copytree
        from unittest.mock import patch
        from crank_lang.frontend.modules import set_cli_collections

        self.addCleanup(set_cli_collections, [])
        other = self.write("other/text/wrap.crk", WRAP.replace("return 3", "return 4"))
        self.assertEqual(self.run_lock()[0], 0)
        original = self.lock.read_bytes().replace(
            b'path = "../shared"', b'path = "../shared"\norigin = "https://example.invalid/shared#rev"')
        self.lock.write_bytes(original)
        mirror = copytree(self.top / "shared", self.top / "mirror")
        set_cli_collections([f"shared={mirror}"])
        with patch("socket.socket", side_effect=AssertionError("network access")):
            compile_path(self.app / "main.crk")
            # The old location still matches, and the replacement file is pinned under other.
            (mirror / "text/wrap.crk").write_bytes(other.read_bytes())
            found = self.fault()
            self.assertEqual(found.code, "E802")
            self.assertIn("shared:text/wrap.crk", found.message)
            self.assertIn(str(mirror), found.message)
            self.assertEqual(self.lock.read_bytes(), original)

            set_cli_collections([])
            self.write("app/crank.toml", ROOTS.replace("../shared", "../missing"))
            found = self.fault()
            self.assertEqual(found.code, "E296")
            self.assertIn("Collection shared root is not a directory", found.message)
            self.assertEqual(self.run_lock(check=True)[0], 2)
            self.assertEqual(self.lock.read_bytes(), original)

    def test_only_effective_local_collection_directories_are_resolved(self):
        import json
        from crank_lang.frontend.modules import set_cli_collections

        self.addCleanup(set_cli_collections, [])
        self.assertEqual(self.run_lock()[0], 0)
        original = self.lock.read_bytes()
        for folder in ("", "bad\x00directory", "https://example.invalid/shared", "git+ssh://host/lib"):
            with self.subTest(folder=folder):
                self.write("app/crank.toml", '[collections]\nshared = ' + json.dumps(folder) + '\n')
                found = self.fault()
                self.assertEqual(found.code, "E296")
                self.assertIn("Collection shared needs a local directory", found.message)
                self.assertEqual(self.run_lock()[0], 2)
                self.assertEqual(self.lock.read_bytes(), original)
                with self.assertRaises(ValueError):
                    set_cli_collections([f"shared={folder}"])
                set_cli_collections([f"shared={self.top / 'shared'}"])
                compile_path(self.app / "main.crk")
                set_cli_collections([])

    def test_missing_lock_is_e802(self):
        found = self.fault()
        self.assertEqual(found.code, "E802")
        self.assertIn(str(self.lock), found.message)
        self.assertEqual((found.token.line, Path(found.token.file).name), (1, "main.crk"))

    def test_one_changed_byte_is_e802_naming_the_file_and_both_digests(self):
        original_digest = lockfile.bytes_digest((self.top / "shared/text/wrap.crk").read_bytes())
        self.run_lock()
        changed = self.write("shared/text/wrap.crk", WRAP.replace("return 3", "return 4"))
        found = self.fault()
        self.assertEqual(found.code, "E802")
        for part in (str(changed), original_digest, lockfile.bytes_digest(changed.read_bytes())):
            self.assertIn(part, found.message)

    def test_file_missing_from_the_lock_is_e802(self):
        self.run_lock()
        self.write("shared/late.crk", "pub fn late() {}\n")
        self.write("app/late_main.crk", 'import "shared:late"\nfn main() { late.late() }\n')
        found = self.fault("app/late_main.crk")
        self.assertEqual(found.code, "E802")
        self.assertIn("late.crk", found.message)

    def test_root_missing_from_the_lock_is_e802(self):
        self.write("app/crank.toml", PACKAGE + '[collections]\nshared = "../shared"\n')
        self.run_lock()
        self.write("app/crank.toml", PACKAGE + ROOTS)
        self.write("app/other_main.crk", 'import "other:idle"\nfn main() { idle.idle() }\n')
        found = self.fault("app/other_main.crk")
        self.assertEqual(found.code, "E802")
        self.assertIn("root other", found.message)

    def test_a_file_never_imported_is_not_hashed_by_a_build(self):
        self.run_lock()
        self.write("other/idle.crk", "pub fn idle() { }\n")
        compile_path(self.app / "main.crk")
        self.assertEqual(self.run_lock(check=True)[0], 1)

    def test_unlocked_skips_the_lock(self):
        lockfile.set_unlocked(True)
        compile_path(self.app / "main.crk")

    def test_program_without_named_imports_needs_no_lock(self):
        self.write("app/plain.crk", "fn main() { print(1) }\n")
        compile_path(self.app / "plain.crk")

    def test_bad_package_key_is_e800_without_named_imports(self):
        self.write("app/plain.crk", "fn main() { print(1) }\n")
        self.write("app/crank.toml", PACKAGE + "allow_unsafe = []\n")
        self.assertEqual(self.fault("app/plain.crk").code, "E800")

    def test_without_package_table_a_missing_lock_is_e802(self):
        self.write("app/crank.toml", ROOTS)
        self.assertEqual(self.fault().code, "E802")

    def test_single_file_without_crank_toml_needs_no_lock(self):
        (self.app / "crank.toml").unlink()
        from crank_lang.frontend.modules import set_cli_collections
        set_cli_collections([f"shared={self.top / 'shared'}"])
        self.addCleanup(set_cli_collections, [])
        self.write("shared/raw.crk", RAW)
        self.write("app/raw_main.crk", 'import "shared:raw"\nfn main() { print(raw.peek()) }\n')
        compile_path(self.app / "main.crk")
        compile_path(self.app / "raw_main.crk")

    def test_e805_holds_without_package_table(self):
        self.write("shared/raw.crk", RAW)
        self.write("app/raw_main.crk", 'import "shared:raw"\nfn main() { print(raw.peek()) }\n')
        self.write("app/crank.toml", ROOTS)
        self.run_lock()
        self.assertEqual(self.fault("app/raw_main.crk").code, "E805")

    def test_cached_result_depends_on_lock_package_and_unlocked(self):
        from crank_lang.incremental.semantic_dependencies import _permissions_identity
        entry = str(self.app / "main.crk")
        self.run_lock()
        first = _permissions_identity(entry)
        self.assertNotEqual(first, "")
        self.write("shared/new.crk", "pub fn new() {}\n")
        self.run_lock()
        second = _permissions_identity(entry)
        self.assertNotEqual(first, second)
        self.write("app/crank.toml", PACKAGE + 'allow-unsafe = ["shared"]\n' + ROOTS)
        third = _permissions_identity(entry)
        self.assertNotEqual(second, third)
        lockfile.set_unlocked(True)
        self.assertNotEqual(third, _permissions_identity(entry))
        self.write("solo/one.crk", "fn main() {}\n")
        lockfile.set_unlocked(False)
        self.assertEqual(_permissions_identity(str(self.top / "solo/one.crk")), "")

    def test_without_package_table_an_existing_lock_is_verified(self):
        self.write("app/crank.toml", ROOTS)
        self.run_lock()
        self.write("shared/text/wrap.crk", WRAP.replace("return 3", "return 4"))
        self.assertEqual(self.fault().code, "E802")

    def test_check_from_the_cache_verifies_the_lock(self):
        self.run_lock()
        crank = Path(__file__).resolve().parents[1] / "crank.py"
        def check(): return subprocess.run([sys.executable, str(crank), "check", "--cache", "on", "main.crk"], cwd=self.app, capture_output=True, text=True)
        self.assertEqual(check().returncode, 0)
        self.write("shared/text/wrap.crk", WRAP.replace("return 3", "return 4"))
        done = check()
        self.assertEqual(done.returncode, 1)
        self.assertIn("E802", done.stdout + done.stderr)

    def test_the_digest_is_of_the_bytes_on_disk(self):
        (self.top / "shared/text/wrap.crk").write_bytes(WRAP.encode())
        self.run_lock()
        compile_path(self.app / "main.crk")
        (self.top / "shared/text/wrap.crk").write_bytes(WRAP.replace("\n", "\r\n").encode())
        found = self.fault()
        self.assertEqual(found.code, "E802")
        self.assertIn(lockfile.bytes_digest(WRAP.replace("\n", "\r\n").encode()), found.message)
        self.assertEqual(self.run_lock(check=True)[0], 1)

    def test_a_moved_root_with_the_same_content_keeps_the_session_key(self):
        from crank_lang.incremental.semantic_dependencies import _permissions_identity
        import shutil
        entry = str(self.app / "main.crk")
        self.run_lock()
        first = _permissions_identity(entry)
        shutil.copytree(self.top / "shared", self.top / "moved")
        self.write("app/crank.toml", (PACKAGE + ROOTS).replace("../shared", "../moved"))
        self.run_lock()
        self.assertIn('path = "../moved"', self.lock.read_text())
        self.assertEqual(_permissions_identity(entry), first)

    def test_unreadable_lock_is_e802(self):
        self.lock.write_text("not toml =")
        self.assertEqual(self.fault().code, "E802")


class AllowUnsafeTests(LockCase):
    def setUp(self):
        super().setUp()
        self.write("shared/raw.crk", RAW)
        self.write("shared/foreign.crk", FOREIGN)
        self.write("app/raw_main.crk", 'import "shared:raw"\nfn main() { print(raw.peek()) }\n')
        self.write("app/foreign_main.crk", 'import "shared:foreign"\nfn main() { foreign.idle() }\n')

    def allow(self, *names, extra=""):
        listed = ", ".join(f'"{name}"' for name in names)
        self.write("app/crank.toml", f'{PACKAGE}allow-unsafe = [{listed}]\n{extra}{ROOTS}')
        self.run_lock()

    def test_unsafe_in_a_pinned_root_is_e805_at_the_import(self):
        self.allow()
        found = self.fault("app/raw_main.crk")
        self.assertEqual(found.code, "E805")
        self.assertIn("uses unsafe", found.message)
        self.assertIn("raw.crk:4", found.message)
        self.assertEqual((found.token.line, Path(found.token.file).name), (1, "raw_main.crk"))

    def test_extern_in_a_pinned_root_is_e805(self):
        self.allow()
        found = self.fault("app/foreign_main.crk")
        self.assertEqual(found.code, "E805")
        self.assertIn("uses extern", found.message)

    def test_allowed_root_passes(self):
        self.allow("shared")
        compile_path(self.app / "raw_main.crk")

    def test_unsafe_through_a_dependency_is_e805_at_the_import_that_reaches_it(self):
        via = self.write("other/via.crk", 'import "shared:raw"\npub fn peek() -> i32 { return raw.peek() }\n')
        self.write("app/via_main.crk", 'import "other:via"\nfn main() { print(via.peek()) }\n')
        self.allow("other")
        found = self.fault("app/via_main.crk")
        self.assertEqual(found.code, "E805")
        self.assertIn("shared is not in allow-unsafe", found.message)
        self.assertEqual(Path(found.token.file).resolve(), via)
        self.allow("shared")
        compile_path(self.app / "via_main.crk")

    def test_safe_file_of_a_root_with_unsafe_elsewhere_passes(self):
        self.allow()
        compile_path(self.app / "main.crk")

    def test_words_in_comments_and_strings_do_not_count(self):
        self.assertIsNone(lockfile.unsafe_word('// unsafe extern\npub fn f() -> i32 { let s = "unsafe"\nreturn 1 }\n'))
        self.assertEqual(lockfile.unsafe_word(RAW).line, 4)

    def test_project_itself_needs_no_entry(self):
        self.write("app/own.crk", RAW.replace("pub fn peek", "fn peek") + "fn main() { print(peek()) }\n")
        self.allow()
        compile_path(self.app / "own.crk")

    def test_unlocked_does_not_switch_off_e805(self):
        self.allow()
        lockfile.set_unlocked(True)
        self.assertEqual(self.fault("app/raw_main.crk").code, "E805")

    def test_permissions_still_limit_an_allowed_root(self):
        self.allow("shared", extra='')
        self.write("app/crank.toml", f'{PACKAGE}allow-unsafe = ["shared"]\n{ROOTS}[permissions]\nproject = ["output"]\nshared = []\n')
        crank = Path(__file__).resolve().parents[1] / "crank.py"
        done = subprocess.run([sys.executable, str(crank), "run", "raw_main.crk"], cwd=self.app, capture_output=True, text=True)
        self.assertEqual(done.returncode, 1)
        self.assertIn("E410", done.stdout + done.stderr)
        self.assertNotIn("E805", done.stdout + done.stderr)

    def test_bad_package_table_is_e800(self):
        for line, part in (('allow-unsafe = "shared"\n', "must be a list"), ('allow-unsafe = ["nowhere"]\n', "not a named root"),
                           ('allow-unsafe = ["project"]\n', "lists project"), ('allow-unsafe = ["shared", "shared"]\n', "twice"),
                           ('version = "1"\n', "unknown key version"), ):
            with self.subTest(line=line):
                self.write("app/crank.toml", PACKAGE + line + ROOTS)
                found = self.fault()
                self.assertEqual(found.code, "E800")
                self.assertIn(part, found.message)
                self.assertEqual(Path(found.token.file).name, "crank.toml")
        self.write("app/crank.toml", '[package]\nname = 3\n' + ROOTS)
        self.assertEqual(self.fault().code, "E800")


if __name__ == "__main__":
    unittest.main()


class ApplicationLockTests(unittest.TestCase):
    def test_application_pins_match_bundled_and_local_sources(self):
        applications = Path(__file__).resolve().parents[1] / "applications"
        # Include workspace members and the documentation index, but avoid
        # walking generated output directories in a developer checkout.
        paths = [*applications.glob("*/crank.lock"), *applications.glob("*/*/crank.lock")]
        for path in sorted(paths):
            with self.subTest(application=str(path.parent.relative_to(applications))):
                report = []
                status = lockfile.lock_command(path.parent, check=True, out=report.append)
                self.assertEqual(status, 0, "\n".join(report))
