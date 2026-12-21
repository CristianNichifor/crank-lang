"""Checked documentation is an opt-in CLI validation and inspection step."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


def cli(folder, *args):
    return subprocess.run([sys.executable, ROOT / "crank", *args], cwd=folder,
                          capture_output=True, text=True, timeout=60)


def project(folder):
    main = folder / "main.crk"
    main.write_text("import lib.{quantity}\nfn main() -> i32 { return quantity() }\n")
    lib = folder / "lib.crk"
    lib.write_text("/// See [Missing].\npub fn quantity() -> i32 { return 0 }\n")
    return main, lib


class CheckedDocCliTests(unittest.TestCase):
    def test_imported_documentation_is_checked_after_a_cache_hit(self):
        with tempfile.TemporaryDirectory() as directory:
            main, lib = project(Path(directory))
            warm = cli(directory, "check", main, "--cache", "on")
            self.assertEqual(warm.returncode, 0, warm.stderr)
            for mode in ("on", "verify"):
                with self.subTest(cache=mode):
                    checked = cli(directory, "check", main, "--check-items", "--cache", mode)
                    self.assertEqual(checked.returncode, 1, checked.stderr)
                    self.assertIn(f"{lib.resolve()}:1:9: error[E821]", checked.stderr)
            view = cli(directory, "check", main, "--check-items", "--json")
            self.assertEqual(view.returncode, 1, view.stderr)
            result = json.loads(view.stdout)
            self.assertFalse(result["ok"])
            self.assertEqual([fault["code"] for fault in result["item_diagnostics"]], ["E821"])
            lib.write_text("/// See [quantity].\npub fn quantity() -> i32 { return 0 }\n")
            clean = cli(directory, "check", main, "--check-items", "--cache", "on")
            self.assertEqual(clean.returncode, 0, clean.stderr)

    def test_build_reuse_does_not_skip_checked_documentation(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            main, lib = project(folder)
            out = folder / "wasm"
            flags = ("--target", "wasm", "--wasm-backend", "direct", "--release", "--reuse-direct", "-o", out)
            warm = cli(directory, "build", main, *flags)
            self.assertEqual(warm.returncode, 0, warm.stderr)
            wasm = out / "module.wasm"
            before = wasm.stat().st_mtime_ns
            checked = cli(directory, "build", main, *flags, "--check-items")
            self.assertEqual(checked.returncode, 1, checked.stderr)
            self.assertIn(f"{lib.resolve()}:1:9: error[E821]", checked.stderr)
            self.assertEqual(checked.stdout, "")
            self.assertEqual(wasm.stat().st_mtime_ns, before)

    def test_checks_only_the_selected_target_or_both_by_default(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            main, lib = project(folder)
            lib.unlink()
            (folder / "lib.native.crk").write_text("/// See [quantity].\npub fn quantity() -> i32 { return 0 }\n")
            wasm = folder / "lib.wasm.crk"
            wasm.write_text("/// See [Missing].\npub fn quantity() -> i32 { return 0 }\n")
            native = cli(directory, "check", main, "--target", "native", "--check-items")
            self.assertEqual(native.returncode, 0, native.stderr)
            for target in [(), ("--target", "wasm")]:
                checked = cli(directory, "check", main, "--check-items", *target)
                self.assertEqual(checked.returncode, 1, checked.stderr)
                self.assertIn(f"{wasm.resolve()}:1:9: error[E821]", checked.stderr)

    def test_doc_json_preserves_example_identity_without_running_it(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "docs.crk"
            path.write_text('''const LIMIT: i32 = 7
/// Café [quantity] uses {LIMIT}.
///
/// ```crk test
/// test "would fail if run" { assert(false) }
/// ```
pub fn quantity() -> i32 { return LIMIT }
''', encoding="utf-8")
            viewed = cli(directory, "doc", path, "--json")
            self.assertEqual(viewed.returncode, 0, viewed.stderr)
            result = json.loads(viewed.stdout)
            self.assertTrue(result["ok"])
            self.assertEqual(result["diagnostics"], [])
            [item] = result["items"]
            [example] = result["examples"]
            self.assertEqual(item["name"], "quantity")
            self.assertEqual(item["example_ids"], [example["id"]])
            self.assertEqual([m.get("symbol", m.get("rendered")) for m in item["mentions"]], ["quantity", "7"])
            link = item["mentions"][0]
            contents = path.read_bytes()
            self.assertEqual(contents[link["byte_offset"]:][:link["byte_length"]], b"[quantity]")
