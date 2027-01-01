"""Static checks for kernel lock ownership. No host files are locked."""
from pathlib import Path
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault
from tools.checks.conformance import checked


PRELUDE = '''import "core:file_lock"
import "core:fs"
import "core:host"
import "core:path"

type Session { held: file_lock.Lock }

fn write() -> fs.Error!void { fail fs.Error.WriteFailed }

fn main() {}
'''


class FileLockOwnershipTests(unittest.TestCase):
    def check(self, source, expected=None):
        with tempfile.TemporaryDirectory() as folder:
            entry = Path(folder) / "main.crk"
            entry.write_text(PRELUDE + source, encoding="utf-8")
            if expected is None:
                checked(entry)
                return
            with self.assertRaises(Fault) as caught:
                checked(entry)
            self.assertEqual(caught.exception.diagnostic.code, expected, str(caught.exception))

    def test_return_move_and_cleanup_on_success_or_failure(self):
        self.check('''
fn enter(folder: ref host.DirectoryAccess, guard: ref path.Path) -> file_lock.Error!Session {
    let held = try file_lock.try_lock(folder, guard)
    return Session { held: move held }
}

fn update(session: Session, observe: bool) -> fs.Error!void {
    let Session { held } = move session
    if observe {
        let written = write()
        try file_lock.unlock(move held)
        try written
        return
    }
    defer file_lock.discard_lock(move held)
    try write()
}
''')

    def test_acquired_handle_must_be_consumed_even_on_error_paths(self):
        for body in (
            "try file_lock.try_lock(folder, guard)",
            "let held = try file_lock.try_lock(folder, guard)",
            "let session = Session { held: try file_lock.try_lock(folder, guard) }",
            """let held = try file_lock.try_lock(folder, guard)
    try write()
    try file_lock.unlock(move held)""",
        ):
            with self.subTest(body=body):
                self.check("""
fn update(folder: ref host.DirectoryAccess, guard: ref path.Path) -> file_lock.Error!void {
    """ + body + """
}
""", "E331")

    def test_deferred_or_completed_release_prevents_another_release(self):
        for first in ("defer file_lock.discard_lock(move held)", "try file_lock.unlock(move held)"):
            with self.subTest(first=first):
                self.check("""
fn finish(held: file_lock.Lock) -> fs.Error!void {
    """ + first + """
    file_lock.discard_lock(move held)
}
""", "E160")

    def test_cannot_copy_or_consume_a_borrow(self):
        self.check("""
fn duplicate(held: file_lock.Lock) {
    let second = held
    file_lock.discard_lock(move held)
    file_lock.discard_lock(move second)
}
""", "E160")
        self.check("""
fn borrow(held: ref file_lock.Lock) {
    file_lock.discard_lock(move held)
}
""", "E160")

    def test_private_handle_cannot_be_substituted_or_extracted(self):
        self.check("""
fn substitute(file: host.FileAccess) -> file_lock.Lock {
    return file_lock.Lock { file: move file }
}
""", "E206")
        self.check("""
fn extract(held: file_lock.Lock) -> host.FileAccess {
    let file_lock.Lock { file } = move held
    return move file
}
""", "E206")
