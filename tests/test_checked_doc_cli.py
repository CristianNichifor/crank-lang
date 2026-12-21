"""Checked documentation is an opt-in CLI validation and inspection step."""
import json
import os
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

    def test_warm_check_tracks_only_the_current_imports(self):
        with tempfile.TemporaryDirectory() as directory:
            main, lib = project(Path(directory))
            self.assertEqual(cli(directory, "check", main, "--cache", "on").returncode, 0)
            for imported in (True, False, True):
                with self.subTest(imported=imported):
                    source = ("import lib.{quantity}\nfn main() -> i32 { return quantity() }\n" if imported
                              else "fn main() -> i32 { return 0 }\n")
                    main.write_text(source)
                    checked = cli(directory, "check", main, "--cache", "on", "--check-items")
                    self.assertEqual(checked.returncode, int(imported), checked.stderr)
                    self.assertEqual(f"{lib.resolve()}:1:9: error[E821]" in checked.stderr, imported)

    def test_build_reuse_does_not_skip_checked_documentation(self):
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            main, lib = project(folder)
            out = folder / "wasm"
            flags = ("--target", "wasm", "--wasm-backend", "direct", "--release", "--reuse-direct", "-o", out)
            valid = lib.read_bytes().replace(b"Missing", b"quantity")
            lib.write_bytes(valid)
            warm = cli(directory, "build", main, *flags, "--check-items")
            self.assertEqual(warm.returncode, 0, warm.stderr)
            self.assertEqual(cli(directory, "check", main, "--cache", "on", "--check-items").returncode, 0)
            wasm = out / "module.wasm"
            before = wasm.stat().st_mtime_ns
            stamp = lib.stat()
            changed = valid.replace(b"[quantity]", b"[quantitx]")
            self.assertEqual(len(changed), len(valid))
            lib.write_bytes(changed)
            os.utime(lib, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            for mode in ("on", "verify"):
                with self.subTest(cache=mode):
                    checked = cli(directory, "check", main, "--cache", mode, "--check-items")
                    self.assertEqual(checked.returncode, 1, checked.stderr)
                    self.assertIn(f"{lib.resolve()}:1:9: error[E821]", checked.stderr)
                    self.assertIn("Did you mean [quantity]?", checked.stderr)
            checked = cli(directory, "build", main, *flags, "--check-items")
            self.assertEqual(checked.returncode, 1, checked.stderr)
            self.assertIn(f"{lib.resolve()}:1:9: error[E821]", checked.stderr)
            self.assertEqual(checked.stdout, "")
            self.assertEqual(wasm.stat().st_mtime_ns, before)
            lib.write_bytes(valid)
            self.assertEqual(cli(directory, "check", main, "--cache", "on", "--check-items").returncode, 0)
            restored = cli(directory, "build", main, *flags, "--check-items")
            self.assertEqual(restored.returncode, 0, restored.stderr)
            self.assertEqual(wasm.stat().st_mtime_ns, before)

    def test_documentation_diagnostics_match_cli_receipts_and_utf16_editor_ranges(self):
        from crank_lang.tooling.lsp_server import uri_from_path
        from tools.bench.benchmark_lsp import Client

        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory).resolve()
            path = folder / "item.crk"
            source = (
                "const LIMIT: i32 = 8\r\n"
                "fn amount() -> i32 { return LIMIT }\r\n"
                "/// 🦀 [amout] {LIMT}\r\n"
                "/// {runtime\r\n"
                "/// value}\r\n"
                "fn main() -> i32 { return amount() }\r\n"
                "/// Detached\r\n"
            )
            raw = source.encode("utf-8")
            path.write_bytes(raw)
            viewed = cli(directory, "doc", path, "--json")
            self.assertEqual(viewed.returncode, 1, viewed.stderr)
            expected = json.loads(viewed.stdout)["diagnostics"]
            self.assertEqual([fault["code"] for fault in expected], ["E821", "E822", "E822", "E820"])
            self.assertEqual([fault.get("replacement") for fault in expected], ["[amount]", "{LIMIT}", None, None])
            raw_spans = (b"[amout]", b"{LIMT}", b"{runtime\r\n/// value}", b"///")
            offsets = [raw.index(text) for text in raw_spans[:-1]] + [raw.rindex(raw_spans[-1])]
            for fault, text, offset in zip(expected, raw_spans, offsets):
                start = fault["byte_offset"]
                self.assertEqual(start, offset)
                self.assertEqual(raw[start:start + fault["byte_length"]], text)
                self.assertEqual(fault["file"], str(path))

            checked = cli(directory, "check", path, "--check-items", "--json")
            self.assertEqual(checked.returncode, 1, checked.stderr)
            self.assertEqual(json.loads(checked.stdout)["item_diagnostics"], expected)
            tested = cli(directory, "test", path, "--docs", "--check-items", "--json")
            self.assertEqual(tested.returncode, 1, tested.stderr)
            self.assertEqual(json.loads(tested.stdout)["diagnostics"], expected)
            verified = cli(directory, "verify", "--phase", "docs", "--checked-docs", path, "--output-dir", folder / "verify")
            self.assertEqual(verified.returncode, 1, verified.stderr)
            receipt = json.loads((folder / "verify/checked-docs.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["diagnostics"], expected)
            built = cli(directory, "build", path, "--check-items", "--target", "wasm", "-o", folder / "build")
            self.assertEqual(built.returncode, 1, built.stderr)
            for fault in expected:
                self.assertIn("{file}:{line}:{column}: error[{code}]: {message}".format(**fault), built.stderr)
                if "hint" in fault:
                    self.assertIn(fault["hint"], built.stderr)
            self.assertFalse((folder / "build").exists())

            client = Client(cwd=folder)
            self.addCleanup(client.stop)
            client.request("initialize", {"capabilities": {}, "initializationOptions": {"checkItemDocs": True}})
            uri = uri_from_path(path)
            client.notify("textDocument/didOpen", {"textDocument": {
                "uri": uri, "version": 1, "languageId": "crank", "text": source}})
            diagnostics = client.diagnostics_for(uri)
            self.assertEqual([issue["code"] for issue in diagnostics], [fault["code"] for fault in expected])

            def position(offset):
                prefix = raw[:offset].decode("utf-8").split("\n")
                return {"line": len(prefix) - 1, "character": len(prefix[-1].encode("utf-16-le")) // 2}

            for issue, fault in zip(diagnostics, expected):
                raw_start = fault["byte_offset"]
                self.assertEqual(issue["range"], {
                    "start": position(raw_start), "end": position(raw_start + fault["byte_length"]),
                })
                self.assertEqual(issue.get("data", {}).get("replacement"), fault.get("replacement"))
                message = fault["message"] + (f"\nhelp: {fault['hint']}" if "hint" in fault else "")
                self.assertEqual(issue["message"], message)
            self.assertEqual(client.close(), 0)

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
