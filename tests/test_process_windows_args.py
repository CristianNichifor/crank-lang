"""Private Microsoft CRT command-line encoding, independent of host support."""
from itertools import product
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
HARNESS = r"""
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include "c_process_windows_args.h"

static uint16_t words[32768], line[32769];
int main(int argc, char **argv) {
    assert(argc == 2);
    size_t room = strtoul(argv[1], NULL, 10);
    assert(room <= 32768);
    FILE *input = fopen("words", "rb");
    assert(input);
    size_t count = fread(words, sizeof *words, 32768, input);
    assert(!ferror(input) && !fclose(input));
    line[0] = line[room] = 42;
    size_t used = uni_process_windows_line(words, count, line, room);
    assert(line[room] == 42 && used <= room);
    if (!used) {
        assert(!room || !line[0]);
        return 42;
    }
    assert(!line[used-1]);
    FILE *output = fopen("line", "wb");
    assert(output && fwrite(line, sizeof *line, used, output) == used);
    assert(!fclose(output));
}
"""


class WindowsArgs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.folder = Path(temp.name)
        cls.exe = cls.folder / "probe.exe"
        source = cls.folder / "probe.c"
        source.write_text(HARNESS)
        subprocess.run(["clang", "-std=c11", "-Wall", "-Wextra", "-Werror",
                        "-I", ROOT / "runtime/c", source, "-o", cls.exe],
                       cwd=cls.folder, check=True, timeout=30)

    def encode(self, words, room=32767):
        encoding = "utf-16-le" if sys.byteorder == "little" else "utf-16-be"
        (self.folder / "words").write_bytes(words.encode(encoding))
        result = subprocess.run([self.exe, str(room)], cwd=self.folder, timeout=10)
        if result.returncode == 42:
            return None
        self.assertEqual(result.returncode, 0)
        return (self.folder / "line").read_bytes().decode(encoding)

    def test_matches_crt_quoting(self):
        args = ["C:\\Program Files\\Crank.exe", "café", "😀", "a\nb", "%PATH% & | < > ^"]
        args += ["".join(chars) for width in range(5)
                 for chars in product('a \\("\t', repeat=width)]
        self.assertEqual(self.encode("\0".join(args) + "\0"), subprocess.list2cmdline(args) + "\0")
        # argv[0] has separate parsing rules from arguments that follow it.
        self.assertEqual(self.encode("a b\\\0a b\\\0"), '"a b\\" "a b\\\\"\0')

    def test_malformed_program_and_words(self):
        for words in ("", "\0", "\0abc\0", "program", 'a"b\0', "a\0b"):
            with self.subTest(words=words):
                self.assertIsNone(self.encode(words))

    def test_bound_counts_quotes_and_utf16_units_including_terminator(self):
        words = "x\0" + "😀" * 16379 + "a b\\\0"
        self.assertIsNone(self.encode(words, 32768))
        words = words.replace("a ", " ")
        expected = subprocess.list2cmdline(words[:-1].split("\0")) + "\0"
        self.assertEqual(len(expected.encode("utf-16-le")), 32767 * 2)
        self.assertEqual(self.encode(words), expected)
        for room in (0, 1, 32766):
            self.assertIsNone(self.encode(words, room))

    @unittest.skipUnless(sys.platform == "win32", "requires the Windows CRT")
    def test_windows_child_receives_exact_arguments(self):
        args = ["", "a\tb", "x y\\", 'a\\"b', "é😀", "%SYSTEMROOT% & echo"]
        code = "import sys,json; print(json.dumps(sys.argv[1:]))"
        words = "\0".join([sys.executable, "-c", code, *args]) + "\0"
        line = self.encode(words)
        self.assertIsNotNone(line)
        child = subprocess.run(line[:-1], executable=sys.executable, capture_output=True,
                               check=True, timeout=15)
        self.assertEqual(json.loads(child.stdout), args)
