"""Safe programs the checker accepts although they read released or ended storage through a view."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from crank_lang.frontend.frontend import Fault
from crank_lang.frontend.modules import compile_path
from crank_lang.ir.ir import lower

# One path gives the source away; the guard is still destroyed on it, and its Cleanup reads the bytes.
DROP_ON_OTHER_PATH = r'''
import "base:cleanup"
import "base:mem"

error Error { include mem.Error }

type Entry { name: []u8, count: u64 }

type Guard { entry: Entry }

impl cleanup.Cleanup for Guard {
    fn cleanup(self: mut Self) { print("drop sees", self.entry.name[0]) }
}

fn eat(bytes: Buffer(u8)) {}

fn work(early: bool) -> Error!void {
    mut heap = system_allocator()
    let bytes = try clone(mut heap, view("abc"))
    let all = view(bytes)
    let guard = Guard { entry: Entry { name: all, count: 1 } }
    if early {
        eat(move bytes)
        return
    }
    print(guard.entry.name.len)
}

fn main() -> Error!void { try work(true) }
'''
# The same without nesting: 221dd91d accepts it too.
DROP_ON_OTHER_PATH_FLAT = r'''
import "base:cleanup"
import "base:mem"

error Error { include mem.Error }

type Guard { name: []u8 }

impl cleanup.Cleanup for Guard {
    fn cleanup(self: mut Self) { print("drop sees", self.name[0]) }
}

fn eat(bytes: Buffer(u8)) {}

fn work(early: bool) -> Error!void {
    mut heap = system_allocator()
    let bytes = try clone(mut heap, view("abc"))
    let all = view(bytes)
    let guard = Guard { name: all }
    if early {
        eat(move bytes)
        return
    }
    print(guard.name.len)
}

fn main() -> Error!void { try work(true) }
'''
# job.part owns storage, so job itself is among the origins of job.part.entry, and job may view itself.
SELF_VIEW_RETURNED = r'''import "base:mem"

error Error { include mem.Error }

type Entry { name: []u8, count: u64 }

type Part { entry: Entry, data: Buffer(u8) }

type Job { part: Part, scratch: [4]u8 }

fn entry_of(text: []u8) -> Entry { return Entry { name: text, count: 1 } }

fn make() -> Error!Job {
    mut heap = system_allocator()
    mut job = Job { part: Part { entry: entry_of("s"), data: try clone(mut heap, view("d")) }, scratch: [4]u8 { 1, 2, 3, 4 } }
    job.part.entry = entry_of(job.scratch[0..])
    return move job
}

fn main() -> Error!void {
    mut job = try make()
    job.scratch[0] = 99
    print(job.part.entry.name[0])
}
'''
SELF_VIEW_DROPPED = r'''
import "base:cleanup"
import "base:mem"

error Error { include mem.Error }

type Entry { name: []u8, count: u64 }

type Guard { entry: Entry }

impl cleanup.Cleanup for Guard {
    fn cleanup(self: mut Self) { print("drop sees", self.entry.name[0]) }
}

type Job { guard: Guard, bytes: Buffer(u8) }

fn entry_of(text: []u8) -> Entry { return Entry { name: text, count: 1 } }

fn main() -> Error!void {
    mut heap = system_allocator()
    mut job = Job { guard: Guard { entry: entry_of("s") }, bytes: try clone(mut heap, view("abc")) }
    job.guard.entry = entry_of(view(job.bytes))
}
'''
# The whole-value alias does not keep job alive: job.bytes is released before the read. Flat records too.
ALIAS_OF_VALUE = r'''import "base:mem"

error Error { include mem.Error }

type Entry { name: []u8, count: u64 }

type Job { entry: Entry, bytes: Buffer(u8) }

fn main() -> Error!void {
    mut heap = system_allocator()
    mut job = Job { entry: Entry { name: "s", count: 1 }, bytes: try clone(mut heap, view("abc")) }
    let alias = mut job
    print(alias.bytes[0])
}
'''
ALIAS_OF_VALUE_FLAT = r'''import "base:mem"

error Error { include mem.Error }

type Entry { name: []u8, bytes: Buffer(u8) }

fn main() -> Error!void {
    mut heap = system_allocator()
    mut entry = Entry { name: "s", bytes: try clone(mut heap, view("abc")) }
    let alias = mut entry
    print(alias.bytes[0])
}
'''


class ViewGaps(unittest.TestCase):
    def refused(self, source, codes):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "main.crk"
            path.write_text(source)
            _, checker, diagnostics, _ = compile_path(path)
            self.assertEqual(diagnostics, [])
            with self.assertRaises(Fault) as caught:
                lower(checker)
        self.assertIn(caught.exception.diagnostic.code, codes)

    def test_source_moved_on_the_path_where_the_guard_is_not_used(self):
        for source in (DROP_ON_OTHER_PATH, DROP_ON_OTHER_PATH_FLAT):
            with self.subTest(source=source): self.refused(source, {"E715", "E172"})

    def test_field_of_an_owning_part_views_its_own_record(self):
        for source in (SELF_VIEW_RETURNED, SELF_VIEW_DROPPED):
            with self.subTest(source=source): self.refused(source, {"E245"})

    def test_mut_alias_keeps_the_value_alive(self):
        crank = Path(__file__).resolve().parents[1] / "crank.py"
        for source in (ALIAS_OF_VALUE, ALIAS_OF_VALUE_FLAT):
            with self.subTest(source=source), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "main.crk"
                path.write_text(source)
                ran = subprocess.run([sys.executable, crank, "run", path], capture_output=True, text=True, timeout=60)
                self.assertEqual((ran.returncode, ran.stdout.splitlines()[:1]), (0, ["97"]), ran.stderr)


if __name__ == "__main__":
    unittest.main()
