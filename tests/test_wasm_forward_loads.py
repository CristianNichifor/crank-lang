import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from crank_lang.backends.direct_wasm import direct_wasm
from tools.checks.conformance import checked
from crank_lang.backends.direct_wasm.direct_wasm import DirectWasmBackend
from crank_lang.backends.direct_wasm.wasm_binary import OP, const, local_get, local_set, local_tee, memory_op, uleb
from crank_lang.backends.direct_wasm.wasm_code import forward_loads

LOAD, STORE = memory_op("i64.load", offset=8), memory_op("i64.store", offset=8)
VOID = b"\x40"
SOURCE = """pub error Error { Deep = "deep" }

fn bump(pos: mut usize, by: usize) { pos += by }

fn twice(pos: mut usize) {
    bump(mut pos, 1)
    bump(mut pos, 2)
}

fn down(pos: mut usize, depth: i64) -> Error!i64 {
    if depth > 20 { fail Error.Deep }
    if depth <= 0 { return pos as i64 }
    pos += 3
    twice(mut pos)
    let got = try down(mut pos, depth - 1)
    pos += 1
    return got + (pos as i64)
}

export extern "C" fn run(value: i64) -> i64 {
    mut pos: usize = 1
    twice(mut pos)
    let got = down(mut pos, value) catch -7
    twice(mut pos)
    return got * 1000 + (pos as i64) / (value - 5)
}
"""


class ForwardLoads(unittest.TestCase):
    def test_load_after_store_reads_the_stored_local(self):
        store = local_get(0) + local_get(1) + STORE
        self.assertEqual(forward_loads(store + local_get(0) + LOAD), store + local_get(1))

    def test_second_load_reads_the_first_copy(self):
        first = local_get(0) + LOAD + local_tee(2) + OP["drop"]
        self.assertEqual(forward_loads(first + local_get(0) + LOAD), first + local_get(2))

    def test_other_offset_or_width_is_kept(self):
        for load in (memory_op("i64.load"), memory_op("i32.load", offset=8), memory_op("i64.load32_u", offset=8)):
            code = local_get(0) + local_get(1) + STORE + local_get(0) + load
            self.assertEqual(forward_loads(code), code)

    def test_store_call_or_local_write_between_keeps_the_load(self):
        between = (local_get(3) + const(1, "i32") + memory_op("i32.store8"), OP["call"] + uleb(0),
                   const(0, "i32") + local_set(0), const(0, "i64") + local_set(1),
                   local_get(3) + local_get(3) + const(1, "i32") + OP["memory.copy"] + b"\x00\x00")
        for middle in between:
            code = local_get(0) + local_get(1) + STORE + middle + local_get(0) + LOAD
            self.assertEqual(forward_loads(code), code)

    def test_computed_address_or_value_records_nothing(self):
        for store in (local_get(0) + const(4, "i32") + OP["i32.add"] + local_get(1) + STORE,
                      local_get(0) + local_get(1) + const(1, "i64") + OP["i64.add"] + STORE):
            code = store + local_get(0) + LOAD
            self.assertEqual(forward_loads(code), code)

    def test_record_survives_a_block_that_kills_nothing(self):
        store = local_get(0) + local_get(1) + STORE
        guard = local_get(3) + OP["if"] + VOID + OP["br"] + uleb(1) + OP["end"]
        self.assertEqual(forward_loads(store + guard + local_get(0) + LOAD), store + guard + local_get(1))

    def test_record_dies_with_a_store_in_one_arm(self):
        store = local_get(0) + local_get(1) + STORE
        for arm in (local_get(3) + local_get(1) + STORE, const(0, "i64") + local_set(1)):
            code = store + local_get(3) + OP["if"] + VOID + arm + OP["end"] + local_get(0) + LOAD
            self.assertEqual(forward_loads(code), code)

    def test_record_made_in_one_arm_does_not_leave_it(self):
        store = local_get(0) + local_get(1) + STORE
        code = local_get(3) + OP["if"] + VOID + store + OP["else"] + local_get(0) + LOAD + OP["drop"] + OP["end"]
        self.assertEqual(forward_loads(code + local_get(0) + LOAD), code + local_get(0) + LOAD)

    def test_loop_starts_without_records(self):
        store = local_get(0) + local_get(1) + STORE
        body = local_get(0) + LOAD + OP["drop"] + local_get(0) + local_get(2) + STORE + local_get(3) + OP["br_if"] + uleb(0)
        code = store + OP["loop"] + VOID + body + OP["end"]
        self.assertEqual(forward_loads(code), code)


@unittest.skipUnless(shutil.which("node"), "Node.js is required")
class ForwardLoadsModule(unittest.TestCase):
    def test_mut_parameters_and_traps_match_unforwarded_code(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "main.crk"
            path.write_text(SOURCE)
            ir = DirectWasmBackend(checked(path)).ir
        script = ("const m=new WebAssembly.Module(require('fs').readFileSync(process.argv[1]));"
                  "const e=new WebAssembly.Instance(m,{}).exports;const out=[];"
                  "for(const v of [0n,1n,3n,5n,19n,20n,21n,40n,-2n])"
                  "{try{out.push(String(e.run(v)))}catch(error){out.push('trap:'+error.message)}}"
                  "console.log(JSON.stringify(out))")
        seen, binaries = [], []
        for forward in (False, True):
            with tempfile.TemporaryDirectory() as temp, mock.patch.object(
                    direct_wasm, "forward_loads", forward_loads if forward else lambda code: code):
                binary, _ = DirectWasmBackend(ir).generate()
                binaries.append(binary)
                path = Path(temp) / "module.wasm"
                path.write_bytes(binary)
                done = subprocess.run(["node", "-e", script, str(path)], capture_output=True, text=True, timeout=60)
                self.assertEqual(done.returncode, 0, done.stderr)
                seen.append(json.loads(done.stdout))
        self.assertNotEqual(binaries[0], binaries[1])
        self.assertEqual(seen[0], seen[1])
        self.assertEqual(seen[0][0], "3999")
        self.assertTrue(seen[0][3].startswith("trap:"))


if __name__ == "__main__":
    unittest.main()
