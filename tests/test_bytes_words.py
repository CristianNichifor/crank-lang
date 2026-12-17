"""core:bytes read_le/read_be/write_le/write_be at every offset around the end of a slice."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TYPES = {"i16": 2, "u16": 2, "i32": 4, "u32": 4, "i64": 8, "u64": 8, "usize": 8}
LENGTH = 11
# Every bit pattern a sign or a swap could lose: no two bytes agree, and several are negative.
DATA = [0x80, 0x01, 0xFE, 0x7F, 0x92, 0x03, 0xC4, 0x55, 0xFF, 0x16, 0xA7]


def value(ty, at, order):
    return int.from_bytes(bytes(DATA[at:at + TYPES[ty]]), order, signed=ty[0] == "i")


def accepted(ty, width):
    lines = [f'test "{ty} inside" {{', f"    let data = [{LENGTH}]u8 {{ {', '.join(map(str, DATA))} }}"]
    for at in range(LENGTH - width + 1):
        for suffix, order in (("le", "little"), ("be", "big")):
            number = value(ty, at, order)
            lines += [f"    assert_equal(bytes.read_{suffix}({ty}, data, {at}), {number})",
                      f"    mut {suffix}{at} = [{LENGTH}]u8 {{ repeat 9 }}",
                      f"    bytes.write_{suffix}({ty}, mut {suffix}{at}, {at}, {number})"]
            lines += [f"    assert_equal({suffix}{at}[{i}], {DATA[i] if at <= i < at + width else 9})" for i in range(LENGTH)]
    return "\n".join(lines + ["}", ""])


def refused(ty, width):
    # at + width wraps for the last two, and a slice shorter than the word has no valid offset.
    cases = [(LENGTH, at) for at in (LENGTH - width + 1, LENGTH, 2**64 - width, 2**64 - 1)] + [(width - 1, 0)]
    for length, at in cases:
        for call in (f"let word = bytes.read_le({ty}, data, at)", f"let word = bytes.read_be({ty}, data, at)",
                     f"bytes.write_le({ty}, mut data, at, 1)", f"bytes.write_be({ty}, mut data, at, 1)"):
            yield (f'test "{call} {length} {at}" traps index_out_of_bounds {{\n    mut data = [{length}]u8 {{ repeat 1 }}\n'
                   f"    let at: usize = {at}\n    {call}\n}}\n")


class BytesWordsTests(unittest.TestCase):
    def test_every_backend_agrees_around_the_end(self):
        tests = [accepted(ty, width) for ty, width in TYPES.items()]
        tests += [case for ty in ("i16", "u32", "u64") for case in refused(ty, TYPES[ty])]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "words.crk"
            path.write_text('import "core:bytes"\n' + "".join(tests))
            ran = subprocess.run([sys.executable, ROOT / "crank.py", "test", "--backend", "all", path],
                                 capture_output=True, text=True, timeout=600)
        self.assertEqual(ran.returncode, 0, (ran.stdout + ran.stderr)[-3000:])
        self.assertEqual(ran.stdout.count(f"{len(tests)}/{len(tests)} tests passed"), 4, ran.stdout[-3000:])


if __name__ == "__main__":
    unittest.main()
