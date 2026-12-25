#!/usr/bin/env python3
"""Programs that leave a task_scope in every way, for the owned results that its tasks hold there.

    python3 tools/checks/task_exits.py --seeds 0:40 [--sanitize address,undefined] [--sanitize thread]

A case is one function with a scope of up to four spawns, a nested scope, explicit joins, steps
that can fail, cancellation and deadlines. Deferred calls take some of the owners. Each bit of its argument makes one task or step fail,
so a run takes every subset of the failures. The program prints each Cleanup as it happens and
live_allocations() after every case, on the sequential and on the parallel executor. All four
backends must print the same, and a case must end with no live allocation.
"""
import argparse
from pathlib import Path
import random
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path: sys.path.insert(0, str(ROOT))

CASES = 6  # functions in one program: one compilation for several scopes
BITS = 5  # failures one case can choose, so at most 32 runs of it per executor

PRELUDE = '''import "base:mem"
import "base:cleanup"

error Low { include mem.Error, include task.Error, First, Second, Third, Body }

// A pool task may destroy it: the second destruction of one value divides by zero.
type Armed { bytes: Buffer(u8), armed: i64 }
impl cleanup.Cleanup for Armed { fn cleanup(self: mut Self) { self.armed = 1 / self.armed - 1 } }
// Its Cleanup prints, so its task runs on the caller between the pooled ones.
type Loud { id: i64 }
impl cleanup.Cleanup for Loud { fn cleanup(self: mut Self) { print("drop", self.id, live_allocations()) } }
type Named { bytes: Buffer(u8), number: i64 }
enum Slot { Free, Held(Buffer(u8)) }

fn busy(n: i64) -> i64 {
    mut sum = n
    for i in 0..2 as i64 { sum = (sum ^ i) + 3 }
    return sum
}
fn bytes(id: i64, how: i64) -> Low!Buffer(u8) {
    mut heap = system_allocator()
    mut made = try buffer(u8, mut heap, 8)
    made[0] = (busy(id) & 7) as u8
    if how == 1 { fail Low.First }
    return move made
}
fn armed(id: i64, how: i64) -> Low!Armed {
    let made = Armed { bytes: try bytes(id, 0), armed: 1 }
    if how == 1 { fail Low.Second }
    return move made
}
fn named(id: i64, how: i64) -> Low!Named { return Named { bytes: try bytes(id, how), number: id } }
fn slot(id: i64, how: i64) -> Low!Slot { return Slot.Held(try bytes(id, how)) }
fn loud(id: i64, how: i64) -> Low!Loud {
    if how == 1 { fail Low.Third }
    return Loud { id: id }
}
fn count(id: i64, how: i64) -> Low!i64 {
    if how == 1 { fail Low.Second }
    return busy(id)
}
fn eat(id: i64, how: i64, gift: Buffer(u8)) -> Low!i64 {
    if how == 1 { fail Low.Third }
    return busy(id) + gift.len as i64
}
fn give(id: i64, how: i64, gift: Buffer(u8)) -> Low!Buffer(u8) {
    if busy(id) == -1 or how == 1 { fail Low.Third }
    return move gift
}
fn watch(id: i64, how: i64, cancel: task.Cancel) -> Low!Buffer(u8) {
    let made = try bytes(id, how)
    try task.check(cancel)
    return move made
}
fn inner(id: i64, how: i64, ex: task.Executor) -> Low!Buffer(u8) {
    try task_scope pair = task.scope(ex, task.Policy.join_all) {
        let left = try spawn pair, bytes(id, how)
        let right = try spawn pair, armed(id + 1, 0)
    }
    return try bytes(id, 0)
}
fn end_bytes(value: Buffer(u8)) { print("end bytes", value.len) }
fn end_armed(value: Armed) { print("end armed", value.armed, value.bytes.len) }
fn end_named(value: Named) { print("end named", value.number, value.bytes.len) }
fn end_slot(value: Slot) { match borrow value { Slot.Free { print("end free") } Slot.Held(held) { print("end held", held.len) } } }
fn end_loud(value: Loud) { print("end loud", value.id) }
fn step(how: i64) -> Low!i64 {
    if how == 1 { fail Low.Body }
    return 1
}
'''

# callee -> (how a joined value is read, its value when the task failed)
RESULTS = {
    "bytes": ("{}.len as i64", None), "armed": ("{}.armed", None), "named": ("{}.number", None),
    "slot": (None, "Slot.Free"), "loud": ("{}.id", "Loud {{ id: {} }}"), "count": ("{}", "-1"),
    "eat": ("{}", "-1"), "give": ("{}.len as i64", None), "watch": ("{}.len as i64", None), "inner": ("{}.len as i64", None),
}
# callee -> the function that a deferred call hands its result to
ENDS = {"bytes": "end_bytes", "give": "end_bytes", "watch": "end_bytes", "inner": "end_bytes",
        "armed": "end_armed", "named": "end_named", "slot": "end_slot", "loud": "end_loud"}
WEIGHTS = {"bytes": 5, "armed": 4, "named": 2, "slot": 3, "loud": 3, "count": 2, "eat": 1, "give": 2, "watch": 2, "inner": 1}


class Case:
    def __init__(self, seed, index):
        self.random = random.Random(f"task-exits:{seed}:{index}")
        self.hands = random.Random(f"task-exits-hand:{seed}:{index}")  # of its own: the cases stay as they were
        self.index, self.bits, self.names = index, 0, 0
        lines = self.scope(0)
        wrapped = self.random.random()
        if wrapped < 0.2: lines = ["for round in 0..2 {", *indented(lines), "}"]
        elif wrapped < 0.35: lines = ["while true {", *indented([*lines, "break"]), "}"]
        before = ["let outer = try armed(90, 0)", *self.hand("armed", "outer")] if self.random.random() < 0.5 else []
        self.lines = [f"fn case_{index}(ex: task.Executor, m: i64) -> Low!i64 {{", "    mut sum: i64 = 0",
                      *indented([*before, *lines]), "    return sum", "}"]

    def fresh(self, prefix):
        self.names += 1
        return f"{prefix}{self.names}"

    def how(self, chance):
        """The failure switch of one task or step: a bit of m, or never."""
        if self.bits == BITS or self.random.random() >= chance: return "0"
        self.bits += 1
        return f"(m >> {self.bits - 1}) & 1"

    def hand(self, kind, name):
        """Sometimes a deferred call takes the owner, which the lines after it still read."""
        return [f"defer {ENDS[kind]}(move {name})"] if kind in ENDS and self.hands.random() < 0.4 else []

    def step(self):
        kind = self.random.choice(("step", "step", "loop", "value"))
        if kind == "loop":
            value = self.fresh("held")
            return ["for i in 0..3 as i64 {", f"    let {value} = Loud {{ id: 100 + i }}", *indented(self.hand("loud", value)),
                    "    if i == 1 { break }",
                    f"    sum += {value}.id + try step({self.how(0.7)})", "}"]
        if kind == "value":
            value = self.fresh("held")
            return [f"let {value} = try armed({self.names}, {self.how(0.4)})", *self.hand("armed", value), f"sum += {value}.armed"]
        return [f"sum += try step({self.how(0.9)})"]

    def spawn(self, scope, token):
        kinds = [kind for kind in WEIGHTS if kind != "watch" or token]
        kind = self.random.choices(kinds, [WEIGHTS[k] for k in kinds])[0]
        handle = self.fresh("t")
        lines, extra = [], ""
        if kind in {"eat", "give"}:
            gift = self.fresh("gift")
            lines, extra = [f"let {gift} = try bytes(9, 0)"], f", move {gift}"
        elif kind == "watch": extra = f", {token}"
        elif kind == "inner": extra = ", ex"
        number = f"try step({self.how(1)})" if self.random.random() < 0.08 else str(self.names)
        return kind, handle, [*lines, f"let {handle} = try spawn {scope}, {kind}({number}, {self.how(0.75)}{extra})"]

    def join(self, kind, handle):
        read, fallback = RESULTS[kind]
        value = self.fresh("got")
        form = self.random.random()
        if form < 0.3: return [f"try task.join(move {handle})"]
        if fallback is not None and form < 0.6:
            taken = f"let {value} = task.join(move {handle}) catch {fallback.format(200 + self.names)}"
        else: taken = f"let {value} = try task.join(move {handle})"
        return [taken, *self.hand(kind, value), *([f"sum += {read.format(value)}"] if read else [])]

    def scope(self, depth):
        choose = self.random
        name = self.fresh("scope")
        lines, waiting, token = [], [], None
        if choose.random() < 0.3: lines.append('defer print("defer", live_allocations())')
        if choose.random() < 0.25:
            token = self.fresh("cancel")
            lines.append(f"let {token} = task.cancel_token({name})")
        spawns = choose.randint(2, 4 if depth == 0 else 3)
        # Most scopes spawn their tasks one after the other, which is what makes a pooled batch.
        loose = choose.random() < 0.35
        nested = depth == 0 and choose.random() < 0.35
        end = choose.choice(("plain", "plain", "plain", "plain", "cancel", "deadline"))
        special = choose.randrange(spawns) if end != "plain" else None
        for at in range(spawns):
            if at == special and end == "cancel":
                lines += [f"if {self.how(1)} == {choose.choice('01')} {{ task.request_cancel({name}) }}"]
            if at == special and end == "deadline":
                span = choose.choice(("0", "1000"))
                lines += [f"let clock{name} = time.test_clock()", f"time.cancel_after({name}, clock{name}, time.from_nanos({span}))"]
            kind, handle, made = self.spawn(name, token)
            lines += made
            waiting.append((kind, handle))
            if loose and choose.random() < 0.3: lines += self.step()
            if loose and choose.random() < 0.3: lines += self.join(*waiting.pop(choose.randrange(len(waiting))))
            if nested and choose.random() < 0.3:
                nested = False
                lines += self.scope(depth + 1)
        if nested: lines += self.scope(depth + 1)
        for _ in range(choose.choice((0, 0, 1, 2, 3))):
            if waiting and choose.random() < 0.7: lines += self.join(*waiting.pop(choose.randrange(len(waiting))))
            else: lines += self.step()
        policy = choose.choice(("join_all", "join_all", "fail_fast"))
        return [f"try task_scope {name} = task.scope(ex, task.Policy.{policy}) {{", *indented(lines), "}"]


def indented(lines):
    return ["    " + line for line in lines]


def generate(seed, cases=CASES):
    """One program with several cases, always the same for a seed."""
    made = [Case(seed, index) for index in range(cases)]
    lines = []
    for case in made:
        name = f"case_{case.index}"
        lines += [*case.lines, f"fn show_{case.index}(ex: task.Executor, m: i64) {{",
                  f'    let got = {name}(ex, m) catch |e| {{ print("{name}", m, e, "live", live_allocations()) return }}',
                  f'    print("{name}", m, got, "live", live_allocations())', "}"]
    lines += ["fn main(host: Host) {"]
    for executor in ("task.sequential()", "task.parallel(host)"):
        lines += [f"    for m in 0..{1 << case.bits} as i64 {{ show_{case.index}({executor}, m) }}" for case in made]
    return PRELUDE + "\n".join([*lines, "}", ""])


def problems(results):
    """What is wrong with {backend: {'status', 'output'}} of a generated program."""
    found = []
    expected = results["interpreter"]["output"].decode().splitlines()
    for name, result in results.items():
        if result["status"] != "exit:0": found.append(f"{name}: {result['status']}")
        lines = result["output"].decode().splitlines()
        if lines != expected:
            at = next((i for i, pair in enumerate(zip(lines, expected)) if pair[0] != pair[1]), min(len(lines), len(expected)))
            found.append(f"{name}: line {at + 1} is {lines[at:at + 1]}, the interpreter has {expected[at:at + 1]}")
        found += [f"{name}: {line}" for line in lines if line.startswith("case_") and not line.endswith(" live 0")][:3]
    half = len(expected) // 2
    if expected[:half] != expected[half:]: found.append("the two executors print different lines")
    return found


def threaded(source, folder, sanitizers, *, threads=4):
    """Run the build for the thread pool under each group of sanitizers: [(name, returncode, stdout, stderr)].

    A group that this Clang cannot link gives None as its return code."""
    subprocess.run([sys.executable, str(ROOT / "crank"), "build", "-o", str(folder), "--target", "native",
                    "--threads", str(threads), str(source)], cwd=ROOT, check=True, capture_output=True, timeout=120)
    cache, runs = Path(folder) / ".native-cache", []
    for name in sanitizers:
        program = Path(folder) / ("san-" + name.replace(",", "-"))
        made = subprocess.run(["clang", "-O0", "-g", f"-fsanitize={name}", "-pthread", f"-DUNI_THREADS={threads}", "-I", str(cache),
                               *map(str, sorted(cache.glob("*.c"))), "-o", str(program), "-lm"],
                              capture_output=True, text=True, timeout=120)
        if made.returncode:
            runs.append((name, None, b"", made.stderr.encode()))
            continue
        done = subprocess.run([str(program)], capture_output=True, timeout=120)
        runs.append((name, done.returncode, done.stdout, done.stderr))
    return runs


def check(seed, folder, sanitizers=(), cases=CASES):
    """The problems of one seed, on four backends and under the sanitizers."""
    from tools.checks.fuzz_differential import execute
    folder = Path(folder)
    results = execute(generate(seed, cases), folder, steps=20_000_000)
    found = problems(results)
    if sanitizers:
        for name, code, output, report in threaded(folder / "main.crk", folder / "threaded", sanitizers):
            if code is None: found.append(f"{name}: not available: {report[:200]}")
            elif code or output != results["native"]["output"]: found.append(f"{name}: exit {code}: {report[:2000].decode(errors='replace')}")
    return found


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seeds", default="0:20")
    parser.add_argument("--sanitize", action="append", default=[])
    parser.add_argument("--show", action="store_true", help="print the program of the first seed and stop")
    args = parser.parse_args(argv)
    low, high = map(int, args.seeds.split(":"))
    if args.show:
        print(generate(low), end="")
        return 0
    failed = 0
    for seed in range(low, high):
        with tempfile.TemporaryDirectory() as folder:
            found = check(seed, folder, args.sanitize)
        failed += bool(found)
        for line in found: print(f"seed {seed}: {line}", flush=True)
    print(f"{high - low} programs, {failed} with a problem")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
