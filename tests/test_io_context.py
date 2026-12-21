"""with IO = context_of(input, output): the bound streams decide what io.read_all and io.write_all reach."""
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
BACKENDS = ('interpreter', 'native', 'wasm', 'direct-wasm')
HEAD = '''import "core:dir"
import "core:host" as caps
import "core:io"
error Error { include io.Error, include task.Error }
fn say(word: []u8) -> io.Error!void using IO { try io.write_all(word) }
fn echo() -> io.Error!void using IO {
    mut heap = system_allocator()
    let bytes = try io.read_all(mut heap)
    try io.write_all(bytes)
}
'''
SPLIT = 'fn main(system: caps.Host) {\n    let caps.Host { stdin, stdout, stderr, files, anywhere, process } = move system\n    dir.discard(move files)\n'


class IoContext(unittest.TestCase):
    def agree(self, body, out, err=b'', data=b''):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'main.crk'
            path.write_text(HEAD + body)
            for backend in BACKENDS:
                with self.subTest(backend=backend):
                    done = subprocess.run([sys.executable, str(ROOT / 'crank.py'), 'run', str(path), '--backend', backend],
                                          input=data, capture_output=True, timeout=120)
                    found = done.stderr
                    if backend == 'interpreter':
                        # Only the CLI timing footer uses the host's line ending.
                        found = re.sub(rb'\[[\d.]+ ms; \d+ interpreter steps\]\r?\n\Z', b'', found)
                    self.assertEqual((done.returncode, done.stdout, found), (0, out, err))

    def test_the_output_goes_to_the_bound_stream(self):
        # Discarding the implicit working directory must not call _close(-1).
        data = b'read\r\n\x1a\x00\n'
        self.agree(SPLIT + '''    with IO = caps.context_of(move stdin, move stderr) { echo() catch |e| { print(e) } }
}
''', b'', data, data)

    def test_an_inner_context_ends_with_its_block(self):
        self.agree('''fn inner(input: caps.Stream, output: caps.Stream) using IO {
    say("a") catch { return }
    with IO = caps.context_of(move input, move output) { say("b") catch { return } }
    say("c") catch { return }
}
fn main(system: caps.Host) {
    with IO = caps.stdio(system) {
        let caps.Host { stdin, stdout, stderr, files, anywhere, process } = move system
        dir.discard(move files)
        inner(move stdin, move stderr)
    }
}
''', b'ac', b'b')

    def test_a_stream_keeps_the_rights_it_has(self):
        # What each stream may do, and what is left after read_only and write_only.
        streams = {'stdin': 1, 'stdout': 2, 'stderr': 2, 'caps.read_only(move stdout)': 0, 'caps.write_only(move stdin)': 0, 'caps.read_only(move stdin)': 1}
        own = lambda name: name if '(' in name else 'move ' + name
        for input_, output in (('stdin', 'caps.read_only(move stdout)'), ('stdout', 'stderr'), ('caps.write_only(move stdin)', 'stderr'),
                               ('stdout', 'stdin'), ('caps.read_only(move stdin)', 'stdout')):
            readable, writable = streams[input_] & 1, streams[output] & 2
            with self.subTest(input=input_, output=output):
                body = SPLIT + f'    with IO = caps.context_of({own(input_)}, {own(output)}) {{' + '''
        mut heap = system_allocator()
        io.write_all("w") catch |e| { print(e) }
        let data = io.read_all(mut heap) catch |e| {
            print(e)
            return
        }
        print(data.len)
    }
}
'''
                to_out = b'w' if output == 'stdout' else b''
                expected = (to_out if writable else b'Error.NoOutputRight\n') + (b'3\n' if readable else b'Error.NoInputRight\n')
                self.agree(body, expected, b'w' if output == 'stderr' else b'', b'abc')

    def test_a_task_binds_io_from_streams_it_owns(self):
        self.agree('''fn job(input: caps.Stream, output: caps.Stream) -> Error!void {
    with IO = caps.context_of(move input, move output) { try echo() }
}
fn run(input: caps.Stream, output: caps.Stream) -> Error!void {
    try task_scope tasks = task.scope(task.sequential(), task.Policy.fail_fast) {
        let done = try spawn tasks, job(move input, move output)
        try task.join(move done)
    }
}
''' + SPLIT + '''    run(move stdin, move stderr) catch |e| { print(e) }
}
''', b'', b'from a task', b'from a task')

    def test_a_refused_right_reaches_the_caller_of_a_task(self):
        self.agree('''fn job(input: caps.Stream, output: caps.Stream) -> Error!void {
    with IO = caps.context_of(move input, move output) { try say("x") }
}
fn run(input: caps.Stream, output: caps.Stream) -> Error!void {
    try task_scope tasks = task.scope(task.sequential(), task.Policy.fail_fast) {
        let done = try spawn tasks, job(move input, move output)
        try task.join(move done)
    }
}
''' + SPLIT + '''    run(move stdin, caps.read_only(move stdout)) catch |e| { print(e) }
}
''', b'Error.NoOutputRight\n')


if __name__ == '__main__':
    unittest.main()
