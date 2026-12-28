"""build.json names the tool, the flags, the sources and the files of a native build, and nothing of the machine."""
from contextlib import chdir
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from crank_lang.backends.c.backend import build
from crank_lang.backends.shared.resource_profile import STACK_TOP
from crank_lang.backends.c.build_facts import BUILD_FACTS, FORMAT, portable_command
from crank_lang.backends.c.native_build import Hardening, digest_file, host_target
from crank_lang.frontend.modules import compile_path

PROGRAM = host_target().program_name
ROOT = Path(__file__).resolve().parents[1]
FILES = {"main.crk": 'import "core:bytes"\nimport part.{twice}\n'
                     'fn main() -> i32 {\n    let found = bytes.inspect("abc")\n    return twice(3) + 1\n}\n',
         "part.crk": "pub fn twice(n: i32) -> i32 { return n + n }\n"}


def readelf(*arguments):
    return subprocess.run(["readelf", "-W", *arguments], check=True, capture_output=True, text=True, timeout=30).stdout


class PortableCommandTests(unittest.TestCase):
    def test_a_command_names_no_folder_and_no_processor_count(self):
        output = Path("/out")
        cache = output / ".native-cache"
        command = [str(Path("/usr/bin/clang")), "-O2", f"-fuse-ld={Path('/usr/bin/ld.lld')}",
                   f"-Wl,--thinlto-cache-dir={cache / 'thinlto'}", "-Wl,--thinlto-jobs=16",
                   str(cache / "a.o"), "-o", str(output / PROGRAM)]
        self.assertEqual(portable_command(command, output),
                         ["clang", "-O2", "-fuse-ld=ld.lld",
                          f"-Wl,--thinlto-cache-dir={Path('.native-cache/thinlto')}",
                          str(Path(".native-cache/a.o")), "-o", PROGRAM])


class BuildIdentityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def test_compiler_digest_tracks_edits_in_a_history_free_checkout(self):
        from crank_lang.backends.c import build_facts
        digests = []
        for name in ("first", "a longer path"):
            folder = self.root / name
            (folder / "crank_lang").mkdir(parents=True)
            (folder / "crank").write_bytes(b"launcher")
            (folder / "crank.py").write_bytes(b"cli")
            source = folder / "crank_lang" / "unit.py"
            with patch.object(build_facts, "_COMPILER_ROOT", folder):
                source.write_bytes(b"a")
                before = build_facts.compiler_sha256()
                source.write_bytes(b"b")
                after = build_facts.compiler_sha256()
                self.assertNotEqual(before, after)
                source.rename(source.with_name("another.py"))
                self.assertNotEqual(after, build_facts.compiler_sha256())
                digests.append((before, after))
        self.assertEqual(*digests)

    def test_facts_follow_the_checked_lock_snapshot_even_after_an_edit(self):
        from crank_lang.frontend import lockfile
        from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
        self.addCleanup(lockfile.set_unlocked, lockfile.unlocked())
        (self.root / "shared").mkdir()
        (self.root / "shared/part.crk").write_text(FILES["part.crk"])
        (self.root / "crank.toml").write_text('[collections]\nshared = "shared"\n')
        entry = self.root / "main.crk"
        entry.write_text('import "shared:part"\nfn main() -> i32 { return part.twice(3) }\n')
        self.assertEqual(lockfile.lock_command(self.root, out=lambda line: None), 0)
        lock = self.root / "crank.lock"
        original = digest_file(lock)
        for unlocked in (False, True):
            lockfile.set_unlocked(unlocked)
            _, checker, diagnostics, _ = compile_path(entry)
            self.assertEqual(diagnostics, [])
            lock.write_bytes(b"invalid lock")
            lockfile.set_unlocked(not unlocked)
            for backend, options in ((build_direct, {}), (build, {"target": "native", "emit": "c"})):
                output = self.root / "out"
                backend(checker, output, build_facts=True, **options)
                facts = json.loads((output / BUILD_FACTS).read_text())
                self.assertEqual(facts["locked"], not unlocked)
                self.assertEqual(facts["lock_sha256"], None if unlocked else original)
                self.assertRegex(facts["compiler_sha256"], r"^[0-9a-f]{64}$")
                self.assertNotIn(str(self.root), json.dumps(facts))

    def test_emit_c_omits_make_paths_and_removes_stale_facts(self):
        receipts = []
        for folder in (self.root / "a", self.root / "a longer folder"):
            folder.mkdir()
            entry = folder / "main.crk"
            entry.write_text('export extern "C" fn four() -> i32 { return 4 }\n')
            _, checker, diagnostics, _ = compile_path(entry)
            self.assertEqual(diagnostics, [])
            output = folder / "out"
            artifacts, _ = build(checker, output, target="native", emit="c", optimize=True)
            self.assertIn(output / BUILD_FACTS, artifacts)
            receipts.append((output / BUILD_FACTS).read_bytes())
            facts = json.loads(receipts[-1])
            self.assertEqual(facts["emit"], "c")
            self.assertEqual(facts["inputs"]["runtime:c_arena_slots_runtime.h"],
                             digest_file(ROOT / "runtime/c/c_arena_slots_runtime.h"))
            self.assertNotIn("runtime:c_stack_watch.h", facts["inputs"])
            self.assertNotIn("clang", facts)
            self.assertFalse(facts["locked"])
            self.assertEqual(facts["outputs"], {name: digest_file(output / name)
                                                for name in ("module.c", "module.h", "module.hpp")})
            build(checker, output, target="native", emit="c")
            self.assertFalse((output / BUILD_FACTS).exists())
        self.assertEqual(*receipts)


@unittest.skipUnless(shutil.which("clang"), "Clang required")
class BuildFactsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def test_a_clang_wasm_build_records_its_one_command(self):
        output, facts = self.build("a", target="wasm", native_artifact=None, native_lto="none")
        second, _ = self.build("zz/second", target="wasm", native_artifact=None, native_lto="none")
        self.assertEqual((output / BUILD_FACTS).read_bytes(), (second / BUILD_FACTS).read_bytes())
        wasm = facts["wasm"]
        self.assertEqual((facts["target"], wasm["backend"], wasm["clang"]["target"]), ("wasm32", "clang", "wasm32"))
        self.assertIn("clang version", wasm["clang"]["version"])
        self.assertEqual(wasm["command"][0], Path(shutil.which("clang")).name)
        self.assertIn("--target=wasm32", wasm["command"])
        self.assertEqual(wasm["command"][-2:], ["-o", "module.wasm"])
        self.assertIn("-Wl,--no-entry", wasm["link_options"])
        self.assertEqual(wasm["link_options"], [word for word in wasm["command"] if word.startswith("-Wl,")])
        self.assertEqual(wasm["stack_size"], str(STACK_TOP))
        self.assertNotIn("hardening", facts)
        self.assertEqual(facts["outputs"]["module.wasm"], digest_file(output / "module.wasm"))
        self.assertLessEqual({"main.crk", "part.crk", "core:bytes.crk", "runtime:c_runtime.h"}, set(facts["inputs"]))

    def test_a_build_of_both_targets_records_native_and_wasm(self):
        output, facts = self.build("a", target="both", native_artifact=None)
        self.assertIn(PROGRAM, facts["link"])
        self.assertEqual(facts["wasm"]["backend"], "clang")
        self.assertLessEqual({PROGRAM, "module.so", "module.wasm"}, set(facts["outputs"]))

    def test_a_direct_wasm_build_records_its_options_sources_and_files(self):
        from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
        found = []
        for name in ("a", "zz/second"):
            folder = self.root / name
            (folder / "source").mkdir(parents=True)
            for file, text in FILES.items():
                (folder / "source" / file).write_text(text, newline="\n")
            _, checker, diagnostics, _ = compile_path(folder / "source" / "main.crk")
            self.assertEqual(diagnostics, [])
            artifacts, _ = build_direct(checker, folder / "out", build_facts=True)
            self.assertIn(folder / "out" / BUILD_FACTS, artifacts)
            found.append(folder / "out")
        first, second = found
        self.assertEqual((first / BUILD_FACTS).read_bytes(), (second / BUILD_FACTS).read_bytes())
        self.assertEqual((first / "module.ir.json").read_bytes(), (second / "module.ir.json").read_bytes())
        self.assertNotIn(str(self.root), (first / "module.ir.json").read_text())
        facts = json.loads((first / BUILD_FACTS).read_text())
        self.assertEqual((facts["target"], facts["wasm"]["backend"]), ("wasm32", "direct"))
        self.assertEqual(facts["wasm"]["stack_size"], 65536)
        self.assertLessEqual({"main.crk", "part.crk", "core:bytes.crk"}, set(facts["inputs"]))
        self.assertFalse([name for name in facts["inputs"] if name.startswith("runtime:")])
        self.assertEqual(set(facts["outputs"]), {"module.wasm", "module.json", "module.ir.json"})
        self.assertEqual(facts["outputs"]["module.wasm"], digest_file(first / "module.wasm"))

    def test_a_build_writes_facts_only_when_asked(self):
        from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
        (self.root / "main.crk").write_text(FILES["main.crk"])
        (self.root / "part.crk").write_text(FILES["part.crk"])
        _, checker, diagnostics, _ = compile_path(self.root / "main.crk")
        self.assertEqual(diagnostics, [])
        output = self.root / "out"
        build_direct(checker, output, build_facts=True)
        self.assertTrue((output / BUILD_FACTS).is_file())
        artifacts, _ = build_direct(checker, output)
        self.assertNotIn(output / BUILD_FACTS, artifacts)
        self.assertFalse((output / BUILD_FACTS).exists())  # a stale record of another build is gone

    def test_freestanding_receipt_matches_verified_object_and_command(self):
        library = {"main.crk": 'export extern "C" fn four(n: i32) -> i32 { return n + n + n + n }\n'}
        options = {"native_artifact": None, "profile": "freestanding"}
        output, facts = self.build("a", library, **options)
        second, _ = self.build("a longer folder", library, **options)
        self.assertEqual((output / BUILD_FACTS).read_bytes(), (second / BUILD_FACTS).read_bytes())
        self.assertEqual(facts["profile"], "freestanding")
        self.assertEqual(facts["native_artifact"], "object")
        self.assertIn("clang version", facts["clang"]["version"])
        evidence = json.loads((output / "module.freestanding.json").read_text())
        self.assertEqual(facts["compile"], evidence["command"])
        self.assertEqual(facts["outputs"]["module.o"], digest_file(output / "module.o"))
        self.assertEqual(facts["outputs"]["module.freestanding.json"], digest_file(output / "module.freestanding.json"))
        self.assertNotIn("link", facts)

    def test_a_static_library_writes_the_same_bytes_in_two_folders(self):
        library = {"main.crk": 'export extern "C" fn four(n: i32) -> i32 { return n + n + n + n }\n'}
        output, facts = self.build("a", library, native_artifact="static")
        second, _ = self.build("zz/second", library, native_artifact="static")
        self.assertEqual((output / BUILD_FACTS).read_bytes(), (second / BUILD_FACTS).read_bytes())
        self.assertEqual(facts["link"], {})
        for name in ("libmodule.a", "module.ir.json"):
            self.assertEqual(facts["outputs"][name], digest_file(output / name))
        # The make rule names real folders, so it has no digest.
        self.assertTrue((output / "module.d").is_file())
        self.assertNotIn("module.d", facts["outputs"])

    def build(self, name, files=FILES, **options):
        """One release program built in its own folder; returns the output folder and the parsed facts."""
        folder = self.root / name
        (folder / "source").mkdir(parents=True)
        for file, text in files.items():
            (folder / "source" / file).write_text(text, newline="\n")
        with chdir(folder):
            _, checker, diagnostics, _ = compile_path(folder / "source" / "main.crk")
            self.assertEqual(diagnostics, [])
            artifacts, _ = build(checker, folder / "out", **{"target": "native", "optimize": True, "native_lto": "none",
                                                             "native_artifact": "exe", **options})
        self.assertIn(folder / "out" / BUILD_FACTS, artifacts)
        return folder / "out", json.loads((folder / "out" / BUILD_FACTS).read_text())

    def test_two_builds_in_two_folders_write_the_same_bytes(self):
        first, facts = self.build("a")
        second, _ = self.build("zz/second and longer")
        text = (first / BUILD_FACTS).read_bytes()
        self.assertEqual(text, (second / BUILD_FACTS).read_bytes())
        self.assertNotIn(json.dumps(str(self.root))[1:-1].encode(), text)
        self.assertNotIn(b'"/', text)  # no word of a command and no name starts at the root folder
        self.assertEqual(text.decode(), (json.dumps(facts, indent=2, sort_keys=True) + "\n").replace("\n", os.linesep))

    def test_facts_name_the_tool_the_sources_and_the_files(self):
        output, facts = self.build("a")
        self.assertEqual(facts["format"], FORMAT)
        self.assertTrue(facts["compiler"])
        self.assertIn("clang version", facts["clang"]["version"])
        self.assertEqual(facts["target"], facts["clang"]["target"])
        machine = facts["host"].split("-")[0]
        if sys.platform == "win32":
            machine = {"amd64": "x86_64", "arm64": "aarch64"}.get(machine, machine)
        self.assertEqual(facts["target"].split("-")[0], machine)
        self.assertLessEqual({"main.crk", "part.crk", "core:bytes.crk", "runtime:c_runtime.h"}, set(facts["inputs"]))
        # A release program reports no trap and this one prints no float, so those files are no input.
        self.assertFalse({"runtime:c_trap_report.h", "runtime:c_float_ryu.h"} & set(facts["inputs"]))
        self.assertEqual(facts["inputs"]["runtime:c_runtime.h"], digest_file(ROOT / "runtime/c/c_runtime.h"))
        self.assertEqual(facts["inputs"]["part.crk"], digest_file(output.parent / "source" / "part.crk"))
        self.assertNotIn("runtime:c_arena_slots_runtime.h", facts["inputs"])
        if sys.platform == "linux":
            self.assertEqual(facts["inputs"]["runtime:c_stack_watch.h"],
                             digest_file(ROOT / "runtime/c/c_stack_watch.h"))
        else:
            self.assertNotIn("runtime:c_stack_watch.h", facts["inputs"])
        self.assertEqual(facts["outputs"][PROGRAM], digest_file(output / PROGRAM))
        self.assertEqual(facts["outputs"]["module.c"], digest_file(output / "module.c"))
        expected = {"module.c", "module.h", "module.json", "module.ir.json", "module.layouts.json", PROGRAM}
        if sys.platform == "win32":
            expected.add("program.pdb")
            self.assertEqual(facts["outputs"]["program.pdb"], digest_file(output / "program.pdb"))
        self.assertEqual(set(facts["outputs"]), expected)
        files = set(__import__("re").findall(r'"file": "([^"]*)"', (output / "module.ir.json").read_text()))
        self.assertLessEqual({"main.crk", "part.crk", "core:bytes.crk"}, files)
        self.assertFalse([file for file in files if file.startswith("/")])
        self.assertEqual(facts["compile"][0], Path(shutil.which("clang")).name)
        self.assertEqual(len(facts["compile"]), len(set(facts["compile"])))
        self.assertIn("-O3", facts["compile"])
        self.assertEqual(facts["link"][PROGRAM][-2:], ["-o", PROGRAM])

    def test_a_changed_source_changes_its_digest_and_no_other_input(self):
        _, before = self.build("a")
        _, after = self.build("b", {**FILES, "part.crk": "pub fn twice(n: i32) -> i32 { return n * 2 }\n"})
        changed = {name for name in before["inputs"] if before["inputs"][name] != after["inputs"][name]}
        self.assertEqual(changed, {"part.crk"})
        self.assertEqual(set(before["inputs"]), set(after["inputs"]))
        self.assertNotEqual(before["outputs"]["module.c"], after["outputs"]["module.c"])

    @unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("readelf"), "Linux and readelf required")
    def test_recorded_flags_match_the_program(self):
        for name, hardening in (("on", Hardening()), ("off", Hardening(position_independent=False,
                                                                       read_only_relocations=False))):
            with self.subTest(name):
                output, facts = self.build(name, hardening=hardening)
                program, link = str(output / "program"), facts["link"]["program"]
                record = facts["hardening"]
                self.assertEqual(record["position_independent"], hardening.position_independent)
                self.assertEqual(record["link_options"]["program"], hardening.link_options(program=True))
                for option in record["compile_options"]: self.assertIn(option, facts["compile"])
                for option in record["link_options"]["program"]: self.assertIn(option, link)
                self.assertEqual("-pie" in link, "DYN (Position-Independent Executable file)" in readelf("-h", program))
                self.assertEqual("-no-pie" in link, "EXEC (Executable file)" in readelf("-h", program))
                self.assertEqual("-Wl,-z,relro,-z,now" in link,
                                 bool(__import__("re").search(r"BIND_NOW|FLAGS_1.*NOW", readelf("-d", program))))
                [stack] = [line for line in readelf("-l", program).splitlines() if "GNU_STACK" in line]
                self.assertEqual("-Wl,-z,noexecstack" in link, stack.split()[-2] == "RW")
                self.assertEqual(subprocess.run([program], timeout=10).returncode, 7)


if __name__ == "__main__":
    unittest.main()
