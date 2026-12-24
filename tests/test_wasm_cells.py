"""Small copies and fills as loads and stores, and cells of memory kept in locals."""
import json
import random
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from crank_lang.backends.direct_wasm.wasm_binary import (OP, Module, const, local_get, local_set, local_tee,
                                                         memory_copy, memory_fill, memory_op, uleb)
from crank_lang.backends.direct_wasm.wasm_bulk import (MAX_BYTES, MAX_COLD_BYTES, expand_small_bulk,
                                                       repeated_functions)
from crank_lang.backends.direct_wasm.wasm_cells import reuse_cells
from crank_lang.backends.direct_wasm.wasm_inline import Function

NODE = shutil.which("node")
BLOCK, LOOP, IF, ELSE, END, DROP = b"\x02\x40", b"\x03\x40", b"\x04\x40", b"\x05", b"\x0b", b"\x1a"
BULK = OP["memory.copy"], OP["memory.fill"]
ADD = OP["i32.add"]
FIRST = 8  # the index of the first local a pass adds


def i32(value):
    return const(value, "i32")


def call(index):
    return OP["call"] + uleb(index)


def load(base, offset=0, name="i64.load"):
    return local_get(base) + memory_op(name, offset=offset)


def store(base, value, offset=0, name="i64.store"):
    return local_get(base) + value + memory_op(name, offset=offset)


def arity(index):
    return 0, 0


def copy(size, target=local_get(0), source=local_get(1)):
    return target + source + i32(size) + memory_copy()


def fill(size, target=local_get(0), value=0):
    return target + i32(value) + i32(size) + memory_fill()


class SmallBulk(unittest.TestCase):
    def kept(self, code, **options):
        self.assertEqual(expand_small_bulk(code, FIRST, arity=arity, **options), (code, ()))

    def test_only_short_constant_lengths_expand(self):
        for make in (copy, fill):
            for size in (1, MAX_BYTES):
                code, added = expand_small_bulk(make(size), FIRST)
                self.assertFalse(any(op in code for op in BULK))
                self.assertEqual(added, ())
            self.kept(make(MAX_BYTES + 1))
            self.kept(make(0))
            self.kept(make(-1))
        self.kept(local_get(0) + local_get(1) + local_get(2) + memory_copy())
        self.kept(fill(8, value=1))
        self.kept(local_get(0) + local_get(1) + i32(8) + memory_fill())

    def test_code_that_runs_once_keeps_the_shorter_form(self):
        cold, long = copy(MAX_COLD_BYTES), copy(MAX_COLD_BYTES + 1)
        self.assertNotIn(BULK[0], expand_small_bulk(cold, FIRST, repeated=False)[0])
        self.kept(long, repeated=False)
        looped = expand_small_bulk(LOOP + long + END + long, FIRST, repeated=False)[0]
        self.assertTrue(looped.endswith(END + long))
        self.assertEqual(looped.count(BULK[0]), 1)

    def test_an_operand_is_read_again_only_while_its_local_is_unwritten(self):
        between = store(2, i32(1), name="i32.store")
        tail = local_get(1) + i32(8) + memory_copy()
        code, added = expand_small_bulk(local_get(0) + between + tail, FIRST, arity=arity)
        self.assertEqual((code, added), (between + local_get(0) + load(1) + memory_op("i64.store"), ()))
        for write in (i32(7) + local_set(0), IF.join((local_get(2), i32(7) + local_set(0) + END))):
            code, added = expand_small_bulk(local_get(0) + write + tail, FIRST, arity=arity)
            self.assertTrue(code.startswith(local_get(0) + write + local_set(FIRST)))
            self.assertEqual(added, ("i32",))

    def test_repeated_functions(self):
        def function(code):
            return Function((), None, (), code)
        functions = {1: function(LOOP + call(2) + END + call(5)), 2: function(call(3)), 3: function(b""),
                     4: function(BLOCK + call(4) + END), 5: function(b""), 6: function(b"")}
        self.assertEqual(repeated_functions(functions), {2, 3, 4})
        self.assertEqual(repeated_functions(functions, (6,)), {2, 3, 4, 6})


class ReuseCells(unittest.TestCase):
    def kept(self, code):
        self.assertEqual(reuse_cells(code, FIRST, arity), (code, ()))

    def reused(self, before, between=b"", again=load(0) + DROP):
        """before, up to its load or store, fills a local that again reads."""
        code, added = reuse_cells(before + between + again, FIRST, arity)
        self.assertEqual(len(added), 1)
        self.assertIn(local_tee(FIRST), code)
        self.assertTrue(code.endswith(between + local_get(FIRST) + DROP), code.hex())

    def test_a_cell_is_read_once(self):
        value = local_get(3) + const(1, "i64") + OP["i64.add"]
        for before in (load(0) + DROP, store(0, value)):
            self.reused(before)
            for between in (store(0, local_get(3), offset=8), i32(5) + local_set(1), load(1) + DROP,
                            local_get(2) + IF + OP["br"] + uleb(0) + END, LOOP + i32(5) + local_set(1) + END):
                self.reused(before, between)

    def test_whatever_may_change_the_cell_ends_it(self):
        for between in (store(1, local_get(3)), store(0, local_get(3), offset=7), i32(5) + local_set(0), call(0),
                        store(0, i32(1), offset=4, name="i32.store"), copy(40), fill(40),
                        i32(0) + OP["memory.grow"] + b"\0" + DROP,
                        i32(9) + local_get(0) + local_set(1) + local_get(3) + memory_op("i64.store")):
            for inside in (between, local_get(2) + IF + between + END, local_get(2) + IF + ELSE + between + END,
                           BLOCK + BLOCK + between + END + END, LOOP + between + END):
                with self.subTest(inside=inside.hex()):
                    self.kept(load(0) + DROP + inside + load(0) + DROP)
        # A loop comes back to its start with what it wrote.
        for write in (store(1, local_get(3)), i32(5) + local_set(0)):
            self.kept(load(0) + DROP + LOOP + load(0) + DROP + write + END)

    def test_a_cell_needs_the_same_kind_of_access(self):
        self.kept(load(0) + DROP + load(0, 8) + load(0, name="i32.load") + load(0, name="f64.load"))
        self.kept(store(0, local_get(2), name="i32.store8") + load(0, name="i32.load8_u"))
        self.kept(store(0, local_get(3), name="i64.store32") + load(0, name="i64.load32_u"))
        self.reused(load(0, name="i32.load8_u") + DROP, again=load(0, name="i32.load8_u") + DROP)
        self.kept(load(0, name="i32.load8_u") + DROP + load(0, name="i32.load8_s"))

    def test_one_load_that_may_not_run_fills_no_local(self):
        self.kept(load(0) + DROP + local_get(2) + IF + load(0) + DROP + END)
        self.kept(load(0) + DROP + BLOCK + load(0) + DROP + END)
        for inside in (local_get(2) + IF + load(0) + DROP + load(0) + DROP + END, LOOP + load(0) + DROP + END):
            self.assertEqual(reuse_cells(load(0) + DROP + inside, FIRST, arity),
                             (load(0) + local_tee(FIRST) + DROP + inside.replace(load(0), local_get(FIRST)), ("i64",)))

    def test_a_cell_read_on_one_path_does_not_leave_it(self):
        read = load(0) + DROP
        for before in (local_get(2) + IF + read + END, local_get(2) + IF + read + ELSE + END,
                       BLOCK + local_get(2) + OP["br_if"] + uleb(0) + read + END, LOOP + read + END):
            self.kept(before + read)
        self.kept(local_get(2) + IF + read + ELSE + read + END)

    def test_a_local_with_an_offset_names_the_cells_of_its_base(self):
        name = local_get(0) + i32(16) + ADD + local_set(1)
        self.reused(name + load(0, 24) + DROP, again=load(1, 8) + DROP)
        self.kept(name + load(1) + DROP + store(0, local_get(3), offset=12) + load(1))
        self.reused(name + load(1) + DROP, store(0, local_get(3), offset=24), load(1) + DROP)
        # The base or the name is written, or the constant is an address.
        self.kept(name + load(1, 8) + DROP + i32(5) + local_set(0) + load(0, 24))
        self.kept(name + i32(5) + local_set(0) + load(0, 24) + DROP + load(1, 8))
        self.kept(name + load(0, 24) + DROP + i32(5) + local_set(1) + load(1, 8))
        self.kept(name.replace(i32(16), i32(4096)) + load(0, 4104) + DROP + load(1, 8))


def generated(rng):
    """The body of f(i32, i32, i32, i64) -> i64: accesses near the end of memory, and control flow."""
    def address():
        base = local_get(rng.randrange(2))
        return base + i32(rng.choice((0, 4, 8, 16))) + ADD if rng.random() < .4 else base

    def value():
        return rng.choice((local_get(3), load(rng.randrange(2), rng.randrange(0, 24, 4)),
                           local_get(3) + load(rng.randrange(2), rng.randrange(0, 24, 4)) + OP["i64.xor"]))

    def step(depth):
        kind = rng.randrange(11 if depth < 3 else 7)
        if kind == 0:
            return address() + address() + i32(rng.randrange(1, MAX_BYTES + 2)) + memory_copy()
        if kind == 1:
            return address() + i32(0) + i32(rng.randrange(1, MAX_BYTES + 2)) + memory_fill()
        if kind == 2:
            return address() + value() + memory_op("i64.store", offset=rng.randrange(0, 24, 4))
        if kind == 3:
            name = rng.choice(("i32.store", "i32.store8"))
            return address() + local_get(2) + memory_op(name, offset=rng.randrange(20))
        if kind == 4:
            return local_get(3) + value() + OP["i64.add"] + local_set(3)
        if kind == 5:
            return address() + local_set(rng.randrange(2))
        if kind == 6:  # an operand pushed before other code
            return address() + step(3) + address() + i32(rng.randrange(1, MAX_BYTES + 1)) + memory_copy()
        body = b"".join(step(depth + 1) for _ in range(rng.randrange(1, 5)))
        if kind == 7:
            return local_get(2) + i32(rng.choice((1, 2, 4))) + OP["i32.and"] + IF + body + ELSE + step(3) + END
        if kind == 8:
            leave = local_get(2) + i32(rng.choice((1, 2, 4))) + OP["i32.and"] + OP["br_if"] + uleb(0)
            return BLOCK + body + leave + step(3) + END
        if kind == 9:
            count = 4 + depth
            return (i32(3) + local_set(count) + LOOP + body + local_get(count) + i32(1) + OP["i32.sub"]
                    + local_tee(count) + OP["br_if"] + uleb(0) + END)
        return body
    return b"".join(step(0) for _ in range(rng.randrange(3, 14))) + local_get(3)


def module(bodies, rewrite):
    built = Module()
    built.declare_memory(1, export="memory")
    for number, body in enumerate(bodies):
        locals_ = ("i32",) * 4
        for run in rewrite:
            body, added = run(body, 4 + len(locals_), arity=arity)
            locals_ += added
        index = built.declare_function(("i32", "i32", "i32", "i64"), "i64", export=f"f{number}")
        built.define_function(index, locals_, body)
    return built.encode()


RUN = """
const fs = require('fs'), out = [];
const load = file => new WebAssembly.Instance(new WebAssembly.Module(fs.readFileSync(file))).exports;
const all = process.argv.slice(1).map(load);
const places = [[64, 64], [64, 70], [80, 68], [64, 200], [65500, 65490], [65512, 64], [-256, 64]];
for (let n = 0; all[0]['f' + n]; n++) for (const [a, b] of places)
  for (const flags of [0, 5, 7]) {
    const seen = all.map(e => {
      const m = new Uint8Array(e.memory.buffer);
      for (let i = 0; i < 400; i++) m[i] = m[65535 - i] = i * 7 + 1;
      let r;
      try { r = String(e['f' + n](a, b, flags, 77n)); } catch (error) { r = 'trap: ' + error.message; }
      return r + Buffer.from(m.slice(0, 400)).toString('hex') + Buffer.from(m.slice(65136)).toString('hex');
    });
    out.push([n, a, b, flags, seen[0].startsWith('trap'), seen.every(s => s === seen[0])]);
  }
console.log(JSON.stringify(out));
"""


@unittest.skipUnless(NODE, "Node.js is required")
class SameEffects(unittest.TestCase):
    def test_results_memory_and_traps_are_those_of_the_plain_code(self):
        rng = random.Random(312)
        bodies = [copy(size) + local_get(3) for size in range(1, MAX_BYTES + 1)]
        bodies += [fill(size) + local_get(3) for size in range(1, MAX_BYTES + 1)]
        bodies += [generated(rng) for _ in range(400)]
        versions = [(), (expand_small_bulk,), (reuse_cells,), (expand_small_bulk, reuse_cells)]
        with tempfile.TemporaryDirectory() as temp:
            paths = []
            for number, rewrite in enumerate(versions):
                paths.append(Path(temp) / f"{number}.wasm")
                paths[-1].write_bytes(module(bodies, rewrite))
            self.assertEqual(len({path.read_bytes() for path in paths}), len(versions))
            done = subprocess.run([NODE, "-e", RUN, *map(str, paths)], capture_output=True, text=True, check=True)
        runs = json.loads(done.stdout)
        self.assertEqual([run for run in runs if not run[-1]], [])
        trapped = sum(run[4] for run in runs)
        self.assertTrue(100 < trapped < len(runs) - 100, trapped)


if __name__ == "__main__":
    unittest.main()
