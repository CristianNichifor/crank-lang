"""Guards that prove index < len drop the native element check; others keep it."""
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from crank_lang.backends.c.native_build import host_target  # noqa: E402
# __builtin_trap raises an illegal instruction or a breakpoint, depending on target.
TRAP_CODES = (0xC000001D, 0x80000003) if sys.platform == 'win32' else (-signal.SIGILL, -signal.SIGTRAP)

SOURCE = """module tests.native_bounds_facts

error Error { Failed }

fn count_spaces(source: []u8) -> usize {
    mut pos: usize = 0
    mut count: usize = 0
    while pos < source.len {
        if source[pos] == 32 { count += 1 }
        pos += 1
    }
    return count
}

fn skip_digits(source: []u8, from: usize) -> usize {
    mut pos = from
    while pos < source.len and source[pos] >= 48 and source[pos] <= 57 { pos += 1 }
    return pos
}

fn byte_or_zero(source: []u8, at: usize) -> u8 {
    if at >= source.len { return 0 }
    return source[at]
}

fn pair_sum(source: []u8, at: usize) -> u8 {
    if at + 1 < source.len { return source[at] + source[at + 1] }
    return 0
}

fn stepped(source: []u8) -> u8 {
    mut pos: usize = 0
    mut last: u8 = 0
    while pos < source.len {
        pos += 1
        if pos < 3 { last = source[pos] }
    }
    return last
}

fn checked_once(source: []u8, at: usize) -> u8 {
    if source[at] != 49 { return source[at] }
    let again = source[at]
    return again
}

fn is_space(byte: u8) -> bool { return byte == 32 }

fn bump(at: mut usize) { at += 7 }

fn copied_index(source: []u8) -> usize {
    mut pos: usize = 0
    mut seen: usize = 0
    while pos < source.len {
        let begin = pos
        if is_space(source[pos]) { seen += begin }
        pos += 1
    }
    return seen
}

fn lent_index(source: []u8) -> u8 {
    mut pos: usize = 0
    mut last: u8 = 0
    while pos < source.len {
        bump(mut pos)
        if pos < 3 { last = source[pos] }
        pos += 1
    }
    return last
}

fn until_space(source: []u8) -> usize {
    mut pos: usize = 0
    mut total: usize = 0
    while true {
        if pos >= source.len { break }
        if source[pos] == 32 { break }
        total += source[pos] as usize
        pos += 1
    }
    return total
}

fn else_exit(source: []u8, at: usize) -> u8 {
    if at < source.len { } else { return 0 }
    return source[at]
}

fn else_moves(source: []u8, at: usize) -> u8 {
    mut pos = at
    if pos < source.len { pos += 1 } else { return 0 }
    return source[pos]
}

fn stepped_pair(source: []u8, at: usize) -> u8 {
    mut pos = at
    if pos + 2 < source.len {
        pos += 1
        let first = source[pos]
        pos += 1
        return first + source[pos]
    }
    return 0
}

fn overstepped(source: []u8, at: usize) -> u8 {
    mut pos = at
    if pos + 1 < source.len {
        pos += 2
        return source[pos]
    }
    return 0
}

fn third_after(source: []u8, at: usize) -> u8 {
    if at > source.len { return 0 }
    let rest = source.len - at
    if 2 < rest { return source[at + 2] }
    return 0
}

fn fixed_sum(values: [4]i32) -> i32 {
    mut sum = 0
    mut i: usize = 0
    while i < 4 { sum += values[i]  i += 1 }
    return sum + values[3]
}

fn fixed_beyond(values: [4]i32) -> i32 {
    mut sum = 0
    mut i: usize = 0
    while i < 5 { if i < 3 { sum += values[i + 1] }  i += 1 }
    return sum
}

fn fixed_unguarded(values: [4]i32, at: usize) -> i32 { return values[at] }

fn after_loop(source: []u8, limit: usize) -> u8 {
    mut i = limit
    while i >= source.len { i -= 1 }
    return source[i]
}

fn after_broken_loop(source: []u8, limit: usize) -> u8 {
    mut i = limit
    while i >= source.len { if i == 100 { break }  i -= 1 }
    return source[i]
}

fn or_read(source: []u8, at: usize) -> u8 {
    if at >= source.len or source[at] == 32 { return 1 }
    return 0
}

fn or_loose(source: []u8, at: usize) -> u8 {
    if at > source.len or source[at] == 32 { return 1 }
    return 0
}

fn unproven(source: []u8, at: usize) -> u8 {
    return source[at]
}

fn main() -> Error!i32 {
    let text = [6]u8 {49, 50, 32, 51, 32, 52}
    print(count_spaces(text), skip_digits(text, 0), byte_or_zero(text, 9), pair_sum(text, 0), stepped(text))
    print(checked_once(text, 0), checked_once(text, 1))
    print(copied_index(text), lent_index(text))
    print(until_space(text), else_exit(text, 1), else_exit(text, 6), else_moves(text, 0))
    print(stepped_pair(text, 0), stepped_pair(text, 3), overstepped(text, 0))
    print(third_after(text, 3), third_after(text, 4))
    let numbers = [4]i32 {1, 2, 3, 4}
    print(fixed_sum(numbers), fixed_beyond(numbers), fixed_unguarded(numbers, 2))
    print(after_loop(text, 9), after_broken_loop(text, 9))
    print(or_read(text, 2), or_read(text, 9), or_read(text, 0), or_loose(text, 3))
    print(unproven(text, 7))
    return 0
}
"""

PROVEN = ('count_spaces', 'skip_digits', 'byte_or_zero', 'pair_sum')
CHECKED = ('stepped', 'checked_once')
LATER = ('is_space', 'bump', 'copied_index', 'lent_index', 'until_space', 'else_exit', 'else_moves', 'stepped_pair', 'overstepped', 'third_after', 'fixed_sum', 'fixed_beyond', 'fixed_unguarded', 'after_loop', 'after_broken_loop', 'or_read', 'or_loose', 'unproven')


def function_bodies(emitted, names):
    """Map each named source function to its C body."""
    emitted = re.sub(r'^#line .*\n', '', emitted, flags=re.M)
    bodies = dict(re.findall(r'u_function_(\w+?)_[0-9a-f]{12}\([^;{]*\)\n\{(.*?)\n\}\n', emitted, re.S))
    return {name: bodies[name] for name in names}


# Probes where the length of a buffer changes between a guard and a read
# without the read's statement naming the record: each read must keep its check.
VOLATILE_HEAD = """module tests.native_bounds_facts
import "base:mem"

error Error { include mem.Error, include mem.PopError, Failed }

type Box { bytes: Buffer(u8), spare: usize }

fn filled(count: usize) -> Error!Box {
    mut heap = system_allocator()
    mut bytes = try buffer(u8, mut heap, count)
    mut next: usize = 0
    while next < bytes.len {
        bytes[next] = next as u8 + 4
        next += 1
    }
    return Box { bytes: move bytes, spare: 0 }
}

fn shrink(box: mut Box) -> Error!void {
    let dropped = try buffer.pop(mut box.bytes)
    box.spare += dropped as usize
}

fn shrink_bytes(bytes: mut Buffer(u8)) -> Error!void {
    let dropped = try buffer.pop(mut bytes)
}

fn shrunk(box: mut Box) -> Error!bool {
    try shrink(mut box)
    return true
}

fn fails() -> Error!u8 { fail Error.Failed }

fn apply(f: ref fn() -> Error!void) -> Error!void { try f() }

fn cut(bytes: mut Buffer(u8)) -> bool {
    let dropped = buffer.pop(mut bytes) catch 0
    return true
}

fn cut_quietly(bytes: mut Buffer(u8)) {
    let dropped = buffer.pop(mut bytes) catch 0
}

fn cut_value(bytes: mut Buffer(u8)) -> u8 {
    let dropped = buffer.pop(mut bytes) catch 0
    return dropped
}
"""

VOLATILE_PROBES = {
    'closure_mut': ("""fn probe(box: mut Box, at: usize) -> Error!u8 {
    if at >= box.bytes.len { return 0 }
    try apply(fn [mut box]() -> Error!void { try shrink(mut box) })
    return box.bytes[at]
}
""", 'try probe(mut box, 3)'),
    'closure_mut_local': ("""fn probe(at: usize) -> Error!u8 {
    mut box = try filled(4)
    if at >= box.bytes.len { return 0 }
    try apply(fn [mut box]() -> Error!void { try shrink(mut box) })
    return box.bytes[at]
}
""", 'try probe(3)'),
    'task_between': ("""fn probe(box: mut Box, at: usize) -> Error!u8 {
    if at >= box.bytes.len { return 0 }
    try task_scope tasks = task.scope(task.sequential(), task.Policy.join_all) {
        let handle = try spawn tasks, shrink(mut box)
        try task.join(move handle)
    }
    return box.bytes[at]
}
""", 'try probe(mut box, 3)'),
    'task_unjoined': ("""fn probe(box: mut Box, at: usize) -> Error!u8 {
    if at >= box.bytes.len { return 0 }
    try task_scope tasks = task.scope(task.sequential(), task.Policy.join_all) {
        let handle = try spawn tasks, shrink(mut box)
    }
    return box.bytes[at]
}
""", 'try probe(mut box, 3)'),
    'alias_guarded': ("""fn probe(box: mut Box, at: usize) -> Error!u8 {
    if at >= box.bytes.len { return 0 }
    let bytes = mut box.bytes
    try shrink_bytes(mut bytes)
    return bytes[at]
}
""", 'try probe(mut box, 3)'),
    'catch_block': ("""fn probe(box: mut Box, at: usize) -> Error!u8 {
    if at >= box.bytes.len { return 0 }
    let got = fails() catch |e| {
        try shrink(mut box)
        return box.bytes[at]
    }
    return got
}
""", 'try probe(mut box, 3)'),
    'match_arm': ("""enum Pick { cut, keep }
fn probe(box: mut Box, at: usize, pick: Pick) -> Error!u8 {
    if at >= box.bytes.len { return 0 }
    match pick {
        Pick.cut { try shrink(mut box) }
        Pick.keep { }
    }
    return box.bytes[at]
}
""", 'try probe(mut box, 3, Pick.cut)'),
    'callee_mut_field': ("""fn probe(box: mut Box, at: usize) -> Error!u8 {
    if at >= box.bytes.len { return 0 }
    try shrink_bytes(mut box.bytes)
    return box.bytes[at]
}
""", 'try probe(mut box, 3)'),
    'same_statement': ("""fn probe(box: mut Box, at: usize) -> Error!u8 {
    if at >= box.bytes.len { return 0 }
    let both = try buffer.pop(mut box.bytes) + box.bytes[at]
    return both
}
""", 'try probe(mut box, 3)'),
    'while_body': ("""fn probe(box: mut Box, at: usize) -> Error!u32 {
    if at >= box.bytes.len { return 0 }
    mut total: u32 = 0
    mut n: usize = 0
    while n < 2 {
        total += box.bytes[at] as u32
        try shrink(mut box)
        n += 1
    }
    return total
}
""", 'try probe(mut box, 3)'),
    'nested_and': ("""fn probe(box: mut Box, at: usize) -> Error!u8 {
    if at < box.bytes.len and (try shrunk(mut box) and box.bytes[at] == 7) { return 1 }
    return 0
}
""", 'try probe(mut box, 3)'),
    'for_rows': ("""fn probe(at: usize) -> Error!u32 {
    mut heap = system_allocator()
    mut rows = try buffer.reserve(Box, mut heap, 2)
    try buffer.push(mut rows, try filled(4))
    try buffer.push(mut rows, try filled(1))
    mut total: u32 = 0
    mut seen = false
    for mut row in rows {
        if seen { total += row.bytes[at] as u32 }
        if at < row.bytes.len { seen = true }
    }
    return total
}
""", 'try probe(3)'),
    'match_int_field': ("""fn probe(box: mut Box, at: usize, pick: i32) -> Error!u8 {
    if at >= box.bytes.len { return 0 }
    match pick {
        1 { let done = cut(mut box.bytes) }
        _ { }
    }
    return box.bytes[at]
}
""", 'try probe(mut box, 3, 1)'),
    'catch_block_field': ("""fn probe(box: mut Box, at: usize) -> Error!u8 {
    if at >= box.bytes.len { return 0 }
    let got = fails() catch |e| {
        let done = cut(mut box.bytes)
        return box.bytes[at]
    }
    return got
}
""", 'try probe(mut box, 3)'),
    'match_arm_field': ("""enum Pick { cut, keep }
fn probe(box: mut Box, at: usize, pick: Pick) -> Error!u8 {
    if at >= box.bytes.len { return 0 }
    match pick {
        Pick.cut { let done = cut(mut box.bytes) }
        Pick.keep { }
    }
    return box.bytes[at]
}
""", 'try probe(mut box, 3, Pick.cut)'),
    'while_body_field': ("""fn probe(box: mut Box, at: usize) -> Error!u32 {
    if at >= box.bytes.len { return 0 }
    mut total: u32 = 0
    mut n: usize = 0
    while n < 2 {
        total += box.bytes[at] as u32
        let done = cut(mut box.bytes)
        n += 1
    }
    return total
}
""", 'try probe(mut box, 3)'),
    'catch_fallback_field': ("""fn probe(box: mut Box, at: usize) -> Error!u8 {
    if at >= box.bytes.len { return 0 }
    let got = fails() catch |e| { if cut(mut box.bytes) { return box.bytes[at] } return 0 }
    return got
}
""", 'try probe(mut box, 3)'),
    'nested_and_field': ("""fn probe(box: mut Box, at: usize) -> Error!u8 {
    if at < box.bytes.len and (cut(mut box.bytes) and box.bytes[at] == 7) { return 1 }
    return 0
}
""", 'try probe(mut box, 3)'),
    'or_field': ("""fn probe(box: mut Box, at: usize) -> Error!u8 {
    if at >= box.bytes.len or (cut(mut box.bytes) and box.bytes[at] == 7) { return 1 }
    return 0
}
""", 'try probe(mut box, 3)'),
    'local_buffer_alias': ("""fn probe(at: usize) -> Error!u8 {
    mut heap = system_allocator()
    mut data = try buffer(u8, mut heap, 4)
    if at >= data.len { return 0 }
    if true {
        let alias = mut data
        let done = cut(mut alias)
    }
    return data[at]
}
""", 'try probe(3)'),
    'if_branch_field': ("""fn probe(box: mut Box, at: usize, go: bool) -> Error!u8 {
    if at >= box.bytes.len { return 0 }
    if go { let done = cut(mut box.bytes) }
    return box.bytes[at]
}
""", 'try probe(mut box, 3, true)'),
    'catch_after_field': ("""fn probe(box: mut Box, at: usize) -> Error!u8 {
    if at >= box.bytes.len { return 0 }
    let got = fails() catch cut_value(mut box.bytes)
    return box.bytes[at] + got
}
""", 'try probe(mut box, 3)'),
    'defer_field': ("""fn probe(box: mut Box, at: usize) -> Error!u8 {
    if at >= box.bytes.len { return 0 }
    if true { defer cut_quietly(mut box.bytes) }
    return box.bytes[at]
}
""", 'try probe(mut box, 3)'),
}


@unittest.skipUnless(shutil.which('clang'), 'Clang is required')
class NativeBoundsFactsTests(unittest.TestCase):
    def test_guarded_reads_skip_the_check_and_unproven_reads_trap(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp, 'bounds.crk')
            source.write_text(SOURCE)
            out = Path(tmp, 'out')
            subprocess.run([sys.executable, str(ROOT / 'crank'), 'build', '--target', 'native',
                            '--native-artifact', 'exe', '-o', str(out), str(source)],
                           check=True, capture_output=True, timeout=120)
            emitted = (out / 'module.c').read_text()
            bodies = function_bodies(emitted, PROVEN + CHECKED + LATER)
            for name in PROVEN:
                with self.subTest(name=name):
                    self.assertNotIn('uni_index(', bodies[name])
                    self.assertIn('.data[(uni_u64)', bodies[name])
            # Copying the index or passing it by value keeps the fact;
            # lending it with mut drops it.
            self.assertNotIn('uni_index(', bodies['copied_index'])
            # An exit in either branch proves the condition's outcome after it.
            self.assertNotIn('uni_index(', bodies['until_space'])
            self.assertNotIn('uni_index(', bodies['else_exit'])
            # A constant step keeps what remains of the guard's slack.
            self.assertNotIn('uni_index(', bodies['stepped_pair'])
            # `let rest = s.len - i` bounds `i + k` through `k < rest`.
            self.assertNotIn('uni_index(', bodies['third_after'])
            # A fixed array needs a literal or a guard below its size; i < 3
            # bounds i + 1 below 4, while i < 5 alone does not.
            self.assertNotIn('uni_index(', bodies['fixed_sum'])
            self.assertNotIn('uni_index(', bodies['fixed_beyond'])
            # A loop without break leaves only through a failed condition.
            self.assertNotIn('uni_index(', bodies['after_loop'])
            # The right operand of `a or b` runs only when `a` failed.
            self.assertNotIn('uni_index(', bodies['or_read'])
            for name in CHECKED + ('lent_index', 'else_moves', 'overstepped', 'fixed_unguarded', 'after_broken_loop', 'or_loose', 'unproven'):
                with self.subTest(name=name):
                    self.assertIn('uni_index(', bodies[name])
            # The first read is checked; the two later reads reuse its check.
            self.assertEqual(bodies['checked_once'].count('uni_index('), 1)
            self.assertEqual(bodies['checked_once'].count('.data[(uni_u64)'), 2)
            run = subprocess.run([str(out / host_target().program_name)], capture_output=True, timeout=60)
            self.assertEqual(run.stdout, b'2 2 0 99 32\n49 50\n6 0\n99 50 0 50\n82 84 32\n52 0\n14 9 3\n52 52\n1 1 0 0\n')
            self.assertIn(run.returncode, TRAP_CODES, run.stderr)

    STEPS = """
fn guarded(source: []u8) -> usize {
    mut pos: usize = 0
    mut count: usize = 0
    while pos < source.len {
        if source[pos] == 32 { count += 1 }
        pos += 1
    }
    return count
}

fn only_steps(source: []u8) -> usize {
    mut pos: usize = 0
    while pos < source.len and source[pos] == 32 { pos += 1 }
    return pos
}

fn unguarded(source: []u8, from: usize) -> usize {
    mut pos = from
    mut count: usize = 0
    while count < source.len {
        count += 1
        pos += 1
    }
    return pos
}

fn far_step(source: []u8, from: usize) -> usize {
    mut pos = from
    if pos < source.len { count_one() }
    pos += 1
    return pos
}

fn count_one() { assert(true) }

fn main() {
    print(guarded("a b c"))
    print(only_steps("  x"))
    print(far_step("ab", 1))
    print(unguarded("ab", 18446744073709551614))
}
"""

    def test_a_step_below_a_length_needs_no_overflow_check(self):
        with TemporaryDirectory() as temporary:
            source, out = Path(temporary) / 'steps.crk', Path(temporary) / 'out'
            source.write_text(self.STEPS)
            built = subprocess.run([sys.executable, str(ROOT / 'crank'), 'build', str(source), '--target', 'native',
                                    '--release', '-o', str(out)], capture_output=True, text=True, timeout=180)
            self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
            code = (out / 'module.c').read_text()
            def checks(name):
                body = re.search(rf'u_function_{name}_\w+\([^;{{]*\)\s*\{{.*?\n\}}', code, re.S)
                self.assertIsNotNone(body, name)
                return body.group(0).count('uni_checked_usize_add(')
            # Only the count keeps its check: pos < len bounds pos + 1.
            self.assertEqual(checks('guarded'), 1)
            # Clang drops this one itself; see CBackend.only_step.
            self.assertEqual(checks('only_steps'), 1)
            # count < len says nothing about pos, nor does a test that is over.
            self.assertEqual(checks('unguarded'), 1)
            self.assertEqual(checks('far_step'), 1)
            run = subprocess.run([str(out / host_target().program_name)], capture_output=True, timeout=60)
            self.assertEqual(run.stdout, b'2\n2\n2\n')
            self.assertIn(run.returncode, TRAP_CODES, run.stderr)

    RANGES = """module tests.native_bounds_ranges

fn widest(data: []u8) -> usize {
    mut pos: usize = 0
    mut most: usize = 0
    while pos < data.len {
        while pos < data.len and data[pos] == 32 { pos += 1 }
        let start = pos
        while pos < data.len and data[pos] != 32 { pos += 1 }
        let word = data[start..pos]
        if word.len > most { most = word.len }
    }
    return most
}

fn bumped(data: []u8) -> usize {
    mut pos: usize = 0
    mut start = pos
    start += 1
    while pos < data.len and data[pos] != 32 { pos += 1 }
    return data[start..pos].len
}

fn rewound(data: []u8) -> usize {
    mut pos: usize = 0
    while pos < data.len and data[pos] != 32 { pos += 1 }
    let start = pos
    pos = 0
    while pos < data.len and data[pos] == 49 { pos += 1 }
    return data[start..pos].len
}

fn main() {
    let text = [7]u8 {49, 50, 32, 51, 32, 52, 53}
    print(widest(text), bumped(text))
    print(rewound(text))
}
"""

    def test_a_scanned_word_needs_no_range_check(self):
        with TemporaryDirectory() as temporary:
            source, out = Path(temporary) / 'ranges.crk', Path(temporary) / 'out'
            source.write_text(self.RANGES)
            built = subprocess.run([sys.executable, str(ROOT / 'crank'), 'build', str(source), '--target', 'native',
                                    '-o', str(out)], capture_output=True, text=True, timeout=180)
            self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
            bodies = function_bodies((out / 'module.c').read_text(), ('widest', 'bumped', 'rewound'))
            # pos <= len past a loop that steps it under pos < len, and start <= pos while
            # start was copied from it and pos only grew.
            self.assertNotIn('uni_range(', bodies['widest'])
            # A start stepped after the copy, or a pos set back, proves nothing.
            self.assertIn('uni_range(', bodies['bumped'])
            self.assertIn('uni_range(', bodies['rewound'])
            for backend in ('interpreter', 'native', 'wasm', 'direct-wasm'):
                with self.subTest(backend=backend):
                    ran = subprocess.run([sys.executable, str(ROOT / 'crank.py'), 'run', str(source), '--backend', backend],
                                         capture_output=True, text=True, cwd=temporary, timeout=180)
                    self.assertEqual(ran.stdout.splitlines()[:1], ['2 1'], ran.stdout + ran.stderr)
                    self.assertNotEqual(ran.returncode, 0)
                    self.assertIn('R004', ran.stdout + ran.stderr)

    def test_a_buffer_changed_unseen_between_guard_and_read_still_traps(self):
        # Closures, tasks, aliases, match arms, catch handlers, defers, loops and
        # callees given the field: each shrinks the buffer to 3 bytes, then reads at 3.
        for name, (probe, call) in VOLATILE_PROBES.items():
            for options in ((), ('--release',)):
                with self.subTest(name, options=options), TemporaryDirectory() as tmp:
                    source, out = Path(tmp, f'{name}.crk'), Path(tmp, 'out')
                    source.write_text(VOLATILE_HEAD + probe
                                      + f"\nfn main() -> Error!void {{\n    mut box = try filled(4)\n    print({call})\n}}\n")
                    built = subprocess.run([sys.executable, str(ROOT / 'crank'), 'build', str(source), '--target', 'native',
                                            *options, '-o', str(out)], capture_output=True, text=True, timeout=180)
                    self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
                    run = subprocess.run([str(out / host_target().program_name)], capture_output=True, timeout=60)
                    self.assertEqual(run.stdout, b'')
                    self.assertIn(run.returncode, TRAP_CODES, run.stderr)
                    if not options:
                        self.assertIn(b'error[R004]: Index 3 is outside', run.stderr)


if __name__ == '__main__':
    unittest.main()
