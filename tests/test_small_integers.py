"""i8, i16 and u16 on four backends against Python integers.

One program exports one function per operation. Every pair of i8 values runs
through each i8 operation, and every pair of edge values through each 16-bit
one. A call that must trap has to trap and nothing else may, so the expected
column comes from Python alone and no backend is the reference.
"""
import json
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

from crank_lang.backends.c.native_build import host_target
from crank_lang.backends.c.backend import build as c_build
from crank_lang.backends.direct_wasm.direct_wasm import build as direct_build
from crank_lang.frontend.frontend import Fault, compile_source
from crank_lang.interpreter.runtime import Cell, Interpreter
from crank_lang.ir.ir import lower

ROOT = Path(__file__).resolve().parents[1]
NODE, CLANG = shutil.which("node"), shutil.which("clang")
SMALL = {"i8": (-128, 127), "i16": (-32768, 32767), "u16": (0, 65535)}
TRAP = 1 << 30  # no operation on 16 bits gives it
ARITHMETIC = {"add": "+", "sub": "-", "mul": "*", "div": "/", "rem": "%", "and": "&", "or": "|", "xor": "^",
              "shl": "<<", "shr": ">>"}
COMPARISONS = {"eq": "==", "ne": "!=", "lt": "<", "le": "<=", "gt": ">", "ge": ">="}


def exact(op, a, b, bits):
    """The mathematical result, or None where the language traps whatever the range is."""
    if op in "/%":
        if b == 0: return None
        quotient = abs(a) // abs(b) * (1 if (a < 0) == (b < 0) else -1)
        return quotient if op == "/" else a - quotient * b
    if op in ("<<", ">>"):
        if not 0 <= b < bits: return None
        return a << b if op == "<<" else a >> b
    return {"+": a + b, "-": a - b, "*": a * b, "&": a & b, "|": a | b, "^": a ^ b,
            "==": a == b, "!=": a != b, "<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b}[op]


def wrapped(value, bits, low):
    return (value - low) % (1 << bits) + low


def edges(low, high, bits):
    near = {0, 1, 2, 3, 7, 10, bits - 1, bits, 127, 128, 180, 181, 182, 255, 256, 257, low, low + 1, high, high - 1}
    near |= {sign * (1 << k) + d for k in (bits // 2, bits - 2, bits - 1) for d in (-1, 0, 1) for sign in (1, -1)}
    return sorted(v for v in near | {-v for v in near} if low <= v <= high)


def program():
    """The source, and for each function its operand list and expected results."""
    source, plan = [], {}

    def define(name, ty, body, expected, result=None, unary=False):
        low, high = SMALL[ty]
        bits = 8 if ty == "i8" else 16
        values = list(range(low, high + 1)) if bits == 8 else edges(low, high, bits)
        source.append(f"export extern \"C\" fn {name}_{ty}(a: {ty}, b: {ty}) -> {result or ty} {{ {body} }}")
        second = [0] if unary else values
        rows = [expected(a, b) for a in values for b in second]
        plan[f"{name}_{ty}"] = (values, second, [TRAP if row is None else int(row) for row in rows])

    for ty, (low, high) in SMALL.items():
        bits = 8 if ty == "i8" else 16

        def checked(op, right=None, low=low, high=high, bits=bits):
            def expected(a, b):
                value = exact(op, a, b if right is None else right, bits)
                return value if value is not None and low <= value <= high else None
            return expected
        for label, op in ARITHMETIC.items():
            define(label, ty, f"return a {op} b", checked(op))
        for label, op in COMPARISONS.items():
            define(label, ty, f"return a {op} b", checked(op), "bool")
        define("wrap", ty, "return int.wrapping_add(a, b)", lambda a, b, bits=bits, low=low: wrapped(a + b, bits, low))
        # A constant operand, a compound assignment and a proven range take other paths.
        define("left", ty, "return a << 3", checked("<<", 3), unary=True)
        define("right", ty, "return a >> 3", checked(">>", 3), unary=True)
        define("times", ty, "return a * 3", checked("*", 3), unary=True)
        define("assign", ty, "mut c = a c += b return c", checked("+"))
        define("bounded", ty, "if a > 100 or a < 0 { return 0 } return a + 27",
               lambda a, b: a + 27 if 0 <= a <= 100 else 0, unary=True)
        define("wide", ty, "return (a as i32 + b as i32) as " + ty, checked("+"))
        define("sign", ty, "return (a as i64) as i32", lambda a, b: a, "i32", unary=True)
        if low: define("minus", ty, "return -a", lambda a, b, low=low: None if a == low else -a, unary=True)
    return "\n".join(source), plan


DRIVER_C = r"""
#include <setjmp.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
static sigjmp_buf back;
static void trapped(int s) { (void)s; siglongjmp(back, 1); }
#define RUN(T, R, f, values, n, second, m) { extern R f(T, T); for (int i = 0; i < n; i++) for (int j = 0; j < m; j++) { \
    volatile int32_t out = 1 << 30; if (!sigsetjmp(back, 1)) out = (int32_t)f((T)values[i], (T)second[j]); \
    int32_t word = out; fwrite(&word, 4, 1, stdout); } }
int main(void) {
    signal(SIGILL, trapped); signal(SIGTRAP, trapped);
"""

# Windows publishes a DLL without an import library. Catch only the two
# hardware exceptions used by Clang for a trap, never access violations.
DRIVER_WINDOWS = r"""
#include <windows.h>
#include <fcntl.h>
#include <io.h>
#include <stdint.h>
#include <stdio.h>
#define RUN(T, R, f, values, n, second, m) { \
    R (*call)(T, T) = (R (*)(T, T))GetProcAddress(library, #f); \
    if (!call) return 2; \
    for (int i = 0; i < n; i++) for (int j = 0; j < m; j++) { \
        int32_t word; \
        __try { word = (int32_t)call((T)values[i], (T)second[j]); } \
        __except (GetExceptionCode() == EXCEPTION_ILLEGAL_INSTRUCTION || GetExceptionCode() == EXCEPTION_BREAKPOINT \
                  ? EXCEPTION_EXECUTE_HANDLER : EXCEPTION_CONTINUE_SEARCH) { word = 1 << 30; } \
        fwrite(&word, 4, 1, stdout); } }
int main(void) {
    HMODULE library = LoadLibraryA("module.so");
    if (!library || _setmode(_fileno(stdout), _O_BINARY) == -1) return 1;
"""

DRIVER_JS = r"""
import {readFile} from 'node:fs/promises';
const {instantiate} = await import(process.argv[1]);
const plan = JSON.parse(await readFile(process.argv[3], 'utf8'));
const manifest = JSON.parse(await readFile(process.argv[2] + '/module.json', 'utf8'));
const module = new WebAssembly.Module(await readFile(process.argv[2] + '/module.wasm'));
let {exports} = await instantiate(module, () => {}), traps = 0;
const out = [];
for (const [name, values, second] of plan) {
  let call = exports[manifest[name].symbol];
  for (const a of values) for (const b of second) {
    try { out.push(call(a, b)); }
    catch (error) {
      // A stack overflow or a wild access is also a RuntimeError, but not a right answer.
      if (!/error\[R00[2357]\]|^(unreachable|divide by zero|remainder by zero)$/.test(error.message)) throw error;
      out.push(1 << 30);
      // A trap does not unwind the shadow stack: start again long before it is used up.
      if (++traps % 256 === 0) { ({exports} = await instantiate(module, () => {})); call = exports[manifest[name].symbol]; }
    }
  }
}
process.stdout.write(Buffer.from(Int32Array.from(out).buffer));
"""


@unittest.skipUnless(NODE and CLANG, "Node and Clang are required")
class SmallIntegerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source, cls.plan = program()
        _, _, cls.checker, diagnostics = compile_source(source)
        if diagnostics: raise AssertionError("\n".join(d.message for d in diagnostics))
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        cls.path = Path(cls.temp.name)

    def compare(self, data):
        actual = struct.unpack(f"{len(data) // 4}i", data)
        self.assertEqual(len(actual), sum(len(rows) for _, _, rows in self.plan.values()))
        wrong, start = [], 0
        for name, (values, second, rows) in self.plan.items():
            got = actual[start:start + len(rows)]
            start += len(rows)
            if got != tuple(rows):
                wrong += [(name, values[i // len(second)], second[i % len(second)], want, have)
                          for i, (want, have) in enumerate(zip(rows, got)) if want != have][:3]
        self.assertEqual(wrong, [], "(function, a, b, expected, actual)")

    def wasm(self, build, name, **options):
        build(self.checker, self.path / name, **options)
        (self.path / "plan.json").write_text(json.dumps([(fn, values, second) for fn, (values, second, _) in self.plan.items()]))
        run = subprocess.run([NODE, "--input-type=module", "-e", DRIVER_JS,
                              (ROOT / "runtime/js/wasm-runtime.mjs").as_uri(), str(self.path / name),
                              str(self.path / "plan.json")], capture_output=True, timeout=120)
        self.assertEqual(run.returncode, 0, run.stderr.decode())
        self.compare(run.stdout)

    def test_direct_wasm(self):
        for trap_reports in (False, True):
            with self.subTest(trap_reports=trap_reports):
                self.wasm(direct_build, f"direct{trap_reports}", trap_reports=trap_reports)

    def test_clang_wasm(self):
        self.wasm(c_build, "clang", target="wasm")

    def test_native(self):
        for optimize in (False, True):
            with self.subTest(optimize=optimize):
                output = self.path / f"native{optimize}"
                c_build(self.checker, output, target="native", native_artifact="shared", optimize=optimize)
                manifest = json.loads((output / "module.json").read_text())
                spell = {"i8": "int8_t", "i16": "int16_t", "u16": "uint16_t", "i32": "int32_t", "bool": "uint8_t"}
                calls = []
                for name, (values, second, _) in self.plan.items():
                    spec = manifest[name]
                    calls.append(f"{{ static const int v[] = {{{','.join(map(str, values))}}}, w[] = {{{','.join(map(str, second))}}};\n"
                                 f"RUN({spell[spec['params'][0]]}, {spell[spec['return']]}, {spec['symbol']}, v, {len(values)}, w, {len(second)}) }}")
                driver = DRIVER_WINDOWS if sys.platform == "win32" else DRIVER_C
                (output / "driver.c").write_text(driver + "\n".join(calls) + "\nreturn 0; }\n")
                target = host_target()
                link = target.link_options() if sys.platform == "win32" else [output / "module.so", f"-Wl,-rpath,{output}"]
                program = output / target.program_name
                subprocess.run([CLANG, "-O1", output / "driver.c", *link, "-o", program], check=True, capture_output=True)
                run = subprocess.run([program], cwd=output, capture_output=True, timeout=120)
                self.assertEqual(run.returncode, 0, run.stderr.decode())
                self.compare(run.stdout)

    def test_interpreter(self):
        typed = lower(self.checker)
        vm = Interpreter(typed, output=lambda text: None, limit=1 << 40)
        out = []

        def run(step, *operands):
            try: return int(step(*operands))
            except Fault as fault:
                if fault.diagnostic.code not in ("R002", "R005", "R007"): raise
                return TRAP
        for name, (values, others, rows) in self.plan.items():
            fn = typed.functions[name]
            first, second = (p.value for p in fn.attrs["params"])

            def called(a, b): return vm.invoke(fn, {first: Cell(a), second: Cell(b)})
            if fn.children[0].kind != "return":
                out += [run(called, a, b) for a in values for b in others]
                continue
            # A whole call per pair takes a minute, nearly all of it to enter the function and
            # read a and b. Every pair runs the operator and its range check; the edges run the call.
            node, ty = fn.children[0].children[0], fn.attrs["return"]
            x, y = Cell(0), Cell(0)
            vm.type_maps, vm.scopes = [{}], [{first: x, second: y}]

            def operator(a, b): return vm.coerce(vm.binary(node.value, a, b, node), ty, node)

            def expression(a, b):
                x.value, y.value = a, b
                return vm.expr(node)
            plain = node.kind == "binary" and [child.kind for child in node.children] == ["name", "name"]
            found = [run(operator if plain else expression, a, b) for a in values for b in others]
            near = set(edges(values[0], values[-1], 8)) if len(values) == 256 else set(values)
            for index, want in enumerate(rows):
                a, b = values[index // len(others)], others[index % len(others)]
                if a in near and b in near and run(called, a, b) != want: self.fail((name, a, b, want))
            out += found
        self.compare(struct.pack(f"{len(out)}i", *out))


    def test_a_c_record_compares_its_small_fields(self):
        source, output = self.path / "record.crk", self.path / "record"
        source.write_text(
            'import "base:c"\nextern "C" type Packet { len: u16, kind: i8, delta: i16 }\n'
            'extern "C" type Mixed { a: i8, b: i16, c: u8, d: u16, e: i32 }\n'
            "fn main() {\n    let p = Packet { len: 65535, kind: -5, delta: -300 }\n"
            "    let q = Packet { len: 65535, kind: 5, delta: -299 }\n"
            "    print(p.len == q.len, p.kind < q.kind, p.delta - q.delta, p.len as i32 + 1, c.size_of(Mixed))\n}")
        build = subprocess.run([sys.executable, str(ROOT / "crank.py"), "build", str(source), "-o", str(output),
                                "--target", "native"], capture_output=True, text=True, timeout=120)
        self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
        run = subprocess.run([output / host_target().program_name], capture_output=True, text=True, timeout=30)
        self.assertEqual((run.returncode, run.stdout), (0, "true true -1 65536 12\n"), run.stderr)


if __name__ == "__main__":
    unittest.main()
