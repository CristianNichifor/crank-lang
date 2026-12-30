"""bytes.strip_prefix and bytes.strip_suffix as an importing program sees them (#488)."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]

# The two shapes the applications write by hand today: a route with a name
# behind it (applications/http_service/service.crk) and a command word with its
# argument (applications/kv/commands.crk).
CALLER = '''import "core:bytes"
import "core:option"

// 2 for an item, 1 for a route without a name, 0 for another route.
fn place(at: []u8) -> u32 {
    match bytes.strip_prefix(at, "/items/") {
        option.Option.Some(name) {
            if name.len == 0 { return 1 }
            return 2
        }
        option.Option.None { return 0 }
    }
}

fn deleted(line: []u8) -> []u8 {
    match bytes.strip_prefix(line, "delete ") {
        option.Option.Some(key) { return key }
        option.Option.None { return line[0..0] }
    }
}

fn stem(name: []u8) -> []u8 {
    match bytes.strip_suffix(name, ".html") {
        option.Option.Some(rest) { return rest }
        option.Option.None { return name }
    }
}

test "a route keeps the name behind its prefix" {
    assert_equal(place("/items/42"), 2)
    assert_equal(place("/items/"), 1)
    assert_equal(place("/items"), 0)
    assert_equal(place("/health"), 0)
}

test "a command keeps its argument" {
    assert(deleted("delete key one") == "key one")
    assert_equal(deleted("delete ").len, 0)
    assert_equal(deleted("deleted key").len, 0)
}

test "a page name loses its ending" {
    assert(stem("guide.html") == "guide")
    assert(stem("guide.md") == "guide.md")
    assert_equal(stem(".html").len, 0)
}
'''


class StripAffixTests(unittest.TestCase):
    def run_tests(self, *options):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "caller.crk"
            source.write_text(CALLER)
            return subprocess.run([sys.executable, str(ROOT / "crank"), "test", str(source), *options],
                                  capture_output=True, text=True, timeout=600)

    def test_library_tests_pass(self):
        run = subprocess.run([sys.executable, str(ROOT / "crank"), "test", str(ROOT / "core" / "bytes.crk")],
                             capture_output=True, text=True, timeout=600)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_importing_program_on_every_backend(self):
        run = self.run_tests("--backend", "all")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)


if __name__ == "__main__":
    unittest.main()
