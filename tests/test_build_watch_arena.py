"""Replay a native runtime switch while a scalar dependency stays unchanged."""
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from tools.bench.benchmark_build_watch import ARTIFACTS, Arm, check_parity
from crank_lang.backends.c import build_facts
from crank_lang.backends.c.native_build import digest_file


LIB = """pub fn answer(x: i32) -> i32 {
    if x > 100 { return 100 }
    return x + 1
}
"""
IMPORT = "import lib.{answer}\n"
ARENA = """import "base:mem"
fn kept(owner: mut Allocator, count: usize) -> usize {
    let data = buffer.reserve(u8, mut owner, count) catch return 0
    return buffer.capacity(data)
}
fn tried(count: usize) -> mem.ArenaError!usize {
    mut heap = system_allocator()
    mut owner = try arena(mut heap, 64)
    return kept(mut owner, count)
}
fn reserved(count: usize) -> usize { return tried(count) catch 0 }
"""
MAIN = "fn main() { let value: i32 = 41 print(answer(value)) }\n"
PLAIN = IMPORT + MAIN
UNREACHED = IMPORT + ARENA + MAIN
REACHED = IMPORT + ARENA + """fn main() {
    let value: i32 = 42
    if reserved(8) < 8 { print(0) } else { print(answer(value)) }
}
"""


@unittest.skipUnless(sys.platform == "linux" and shutil.which("clang"), "requires native Linux watch")
class NativeArenaWatchTests(unittest.TestCase):
    def checked_inputs(self, arm, sources, arena):
        names = (*ARTIFACTS, "module.ir.json", arm.executable.name, "build.json")
        _, facts = build_facts._read_reproduction(arm.output / name for name in names)
        inputs = facts["inputs"]
        for source in sources:
            self.assertEqual(inputs[source.name], digest_file(source))
        runtime = {"runtime:" + Path(path).name: digest_file(path) for path in arm.watch.files.runtime}
        self.assertIn("runtime:c_runtime.h", runtime)
        self.assertEqual("runtime:c_arena_runtime.h" in runtime, arena)
        self.assertEqual({key: inputs[key] for key in inputs if key.startswith("runtime:")}, runtime)
        return inputs

    @patch.dict(os.environ, {"CRANK_NATIVE_OBJECT_CACHE": "", "UNI_NATIVE_JOBS": "1"})
    def test_arena_reachability_and_reversion(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            entry, lib = root / "main.crk", root / "lib.crk"
            lib.write_text(LIB)
            entry.write_text(PLAIN)
            resident = Arm(entry, root / "resident", incremental=True, facts=True)
            references = {}
            # Dropping the call removes the runtime while the helpers still
            # require provenance analysis. Removing the helpers drops both.
            steps = ((PLAIN, False), (REACHED, True), (UNREACHED, False),
                     (REACHED, True), (PLAIN, False))
            for number, (text, arena) in enumerate(steps, 1):
                with self.subTest(round=number):
                    actual, _ = resident.sample(number, (entry, text) if number > 1 else None)
                    self.assertEqual(resident.watch.store.keep_lowered.provenance, text != PLAIN)
                    inputs = self.checked_inputs(resident, (entry, lib), arena)
                    receipt = json.loads((resident.output / ".native-cache" / "build.json").read_text())
                    units = {unit["module"]: unit for unit in receipt["units"]}
                    keys = {name: unit["key"] for name, unit in units.items()}
                    if text in references:
                        # Reuse the independent cold result only for an exact source reversal.
                        expected, expected_inputs, original_keys = references[text]
                        self.assertEqual(keys, original_keys)
                        for name, unit in units.items():
                            self.assertTrue(unit["reused"], name)
                    else:
                        fresh = Arm(entry, root / f"fresh-{number}", incremental=False, facts=True)
                        expected, _ = fresh.sample(1)
                        expected_inputs = self.checked_inputs(fresh, (entry, lib), arena)
                        references[text] = expected, expected_inputs, keys
                        if arena:
                            # Both units consume the generated runtime header.
                            for name in ("runtime", "module:" + str(lib)):
                                self.assertNotEqual(keys[name], references[PLAIN][2][name])
                                self.assertFalse(units[name]["reused"], name)
                    self.assertEqual(inputs, expected_inputs)
                    check_parity(expected, actual, b"43\n" if arena else b"42\n")
