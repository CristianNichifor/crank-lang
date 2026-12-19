"""Back-to-back scalar stores through one buffer index check it once."""
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from crank_lang.backends.c.native_build import host_target  # noqa: E402

SOURCE = """module tests.repeated_index
import "base:mem"

error Error { include mem.Error }

type Node {
    left: usize
    right: usize
}

fn store(nodes: mut Buffer(Node), a: usize, b: usize) -> usize {
    nodes[a].left = 1
    nodes[a].right = 2
    nodes[b].left = 3
    return a
}

fn main() -> Error!i32 {
    mut heap = system_allocator()
    mut nodes = try buffer.reserve(Node, mut heap, 2)
    try buffer.push(mut nodes, Node {left: 0, right: 0})
    let first = store(mut nodes, 0, 0)
    print(nodes[first].left, nodes[first].right)
    let second = store(mut nodes, 1, 0)
    print(second)
    return 0
}
"""


@unittest.skipUnless(shutil.which('clang'), 'Clang is required')
class RepeatedIndexTests(unittest.TestCase):
    def test_second_store_reuses_the_first_check_and_still_traps(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp, 'repeated.crk')
            source.write_text(SOURCE)
            out = Path(tmp, 'out')
            subprocess.run([sys.executable, str(ROOT / 'crank'), 'build', '--target', 'native',
                            '--native-artifact', 'exe', '-o', str(out), str(source)],
                           check=True, capture_output=True, timeout=120)
            emitted = re.sub(r'^#line .*\n', '', (out / 'module.c').read_text(), flags=re.M)
            body = re.search(r'u_function_\w+\([^;{]*\)\n\{(.*?)\n\}\n', emitted, re.S).group(1)
            self.assertEqual(body.count('uni_index('), 2)
            self.assertEqual(body.count('.data[(uni_u64)(uni_i64)'), 1)
            run = subprocess.run([str(out / host_target().program_name)], capture_output=True, timeout=60)
            self.assertEqual(run.stdout, b'3 2\n')
            self.assertNotEqual(run.returncode, 0)


if __name__ == '__main__':
    unittest.main()
