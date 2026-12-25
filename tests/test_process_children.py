"""process.Children: several running programs. Here on native; two modules beside this one run the same tests otherwise."""
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
WINDOWS = sys.platform == "win32"
# The arguments are a mode, the number of jobs, the limit of each stream and the commands,
# each one word of Python that the program gives to PYTHON -I -S -c.
PROGRAM = r'''import "core:byte_builder"
import "core:bytes"
import "core:host" as host_api
import "core:io"
import "core:option"
import "core:parse"
import "core:process"

error Error { include process.Error, include host_api.Error, include io.Error, include parse.Error, OnPurpose = "on purpose" }

fn started(access: ref host_api.ProcessAccess, running: mut process.Children, python: []u8, script: []u8, tag: usize, limit: usize) -> Error!void {
    mut heap = system_allocator()
    mut command = try process.command(mut heap, python)
    if script.len > 0 {
        try process.add(mut command, "-I")
        try process.add(mut command, "-S")
        try process.add(mut command, "-c")
        try process.add(mut command, script)
    }
    try process.start(access, mut running, command, tag, limit)
}

// One child whose end is waited for.
fn single(host: ref host_api.Host, python: []u8, script: []u8) -> Error!void {
    mut heap = system_allocator()
    mut command = try process.command(mut heap, python)
    try process.add(mut command, "-c")
    try process.add(mut command, script)
    mut output = try byte_builder.new(mut heap)
    mut errors = try byte_builder.new(mut heap)
    let status = try process.run(host.process, command, mut output, mut errors)
    print("run", status)
    try io.write_stream(host.stdout, byte_builder.into_bytes(move output))
}

// False when nothing runs any more.
fn next(host: ref host_api.Host, running: mut process.Children, shown: bool) -> Error!bool {
    mut heap = system_allocator()
    mut output = try byte_builder.new(mut heap)
    mut errors = try byte_builder.new(mut heap)
    match try process.wait_any(mut running, mut output, mut errors) {
        option.Option.None { return false }
        option.Option.Some(ended) {
            print(ended.tag, ended.status, byte_builder.len(mut output), byte_builder.len(mut errors), ended.stdout_truncated, ended.stderr_truncated)
            if shown { try io.write_stream(host.stdout, byte_builder.into_bytes(move output)) }
            return true
        }
    }
}

fn pool(host: ref host_api.Host, python: []u8, words: []u8, jobs: usize, limit: usize, shown: bool) -> Error!void {
    mut heap = system_allocator()
    mut running = try process.children(mut heap)
    mut at: usize = 0
    mut tag: usize = 0
    while true {
        while at < words.len and process.count(running) < jobs {
            let script = bytes.until(words, 0, at)
            at += script.len + 1
            started(host.process, mut running, python, script, tag, limit) catch |why| { print(tag, error_message(why)) }
            tag += 1
        }
        if !try next(host, mut running, shown) { return }
    }
}

// Starts what the words say and leaves in three ways while it runs.
fn leave(host: ref host_api.Host, python: []u8, words: []u8, limit: usize, way: []u8) -> Error!void {
    mut heap = system_allocator()
    mut running = try process.children(mut heap)
    mut at: usize = 0
    while at < words.len {
        let script = bytes.until(words, 0, at)
        at += script.len + 1
        try started(host.process, mut running, python, script, 5, limit)
    }
    let first = try next(host, mut running, false)
    if way == "try" { try started(host.process, mut running, "crank-no-such-program", "", 6, limit) }
    if way == "fail" { fail Error.OnPurpose }
    print("left", process.count(running))
}

fn main(host: Host) -> Error!void {
    mut heap = system_allocator()
    let words = try os.args(host, mut heap)
    mut at: usize = 0
    let python = bytes.until(words, 0, at)
    at += python.len + 1
    let mode = bytes.until(words, 0, at)
    at += mode.len + 1
    let jobs = bytes.until(words, 0, at)
    at += jobs.len + 1
    let bound = bytes.until(words, 0, at)
    at += bound.len + 1
    let limit = try parse.value(usize, bound)
    let scripts = words[at..]
    if mode == "pool" { try pool(host, python, scripts, try parse.value(usize, jobs), limit, false) }
    else if mode == "show" { try pool(host, python, scripts, try parse.value(usize, jobs), limit, true) }
    else if mode == "two" {
        // The first command runs in its own group, beside those of the second and a process.run.
        mut other = try process.children(mut heap)
        let first = bytes.until(scripts, 0, 0)
        try started(host.process, mut other, python, first, 100, limit)
        let second = bytes.until(scripts, 0, first.len + 1)
        try single(host, python, second)
        try pool(host, python, scripts[first.len + second.len + 2..], 2, limit, false)
        print(try next(host, mut other, false), process.count(other), try next(host, mut other, false))
    } else if mode == "missing" {
        mut running = try process.children(mut heap)
        for tag in 0..2 {
            started(host.process, mut running, "crank-no-such-program", "", tag, limit) catch |why| { print(tag, error_message(why)) }
        }
        print(process.count(running))
    } else {
        // The last command looks at what is left when the group is gone.
        let check = bytes.until(scripts, 0, 0)
        leave(host, python, scripts[check.len + 1..], limit, mode) catch |why| { print(error_message(why)) }
        try single(host, python, check)
    }
}
'''
# Says to the test that it runs. The test sees the end of the connection when it dies.
REPORT = ("import socket, sys, time; s = socket.create_connection(('127.0.0.1', {port})); s.sendall(b'x')\n"
          "time.sleep(60)")
# What of the parent is left: other children, zombies too, and descriptors.
LEFT = r"""import os
parent = os.getppid()
def stat(p):
    try: return open(f'/proc/{p}/stat').read().rsplit(')', 1)[1].split()
    except OSError: return ['', '0']
print([p for p in os.listdir('/proc') if p.isdigit() and int(p) != os.getpid() and stat(p)[1] == str(parent)])
# The two captures of this command itself belong there.
held = [os.readlink(f'/proc/{parent}/fd/{f}') for f in os.listdir(f'/proc/{parent}/fd') if int(f) > 2]
print(len([name for name in held if name != '/dev/urandom']))
"""
OPEN = r"""import os, time
def is_open(fd):
    try: os.fstat(fd)
    except OSError: return False
    return True
found = [fd for fd in range(3, 400) if is_open(fd)]
time.sleep(0.03)
print(found)
"""


class Programs:
    """The tests, which each backend runs with its own command. Every program has a time limit."""

    @classmethod
    def setUpClass(cls):
        cls.home = Path(tempfile.mkdtemp())
        cls.addClassCleanup(shutil.rmtree, cls.home, ignore_errors=True)
        cls.source = cls.home / "main.crk"
        cls.source.write_text(PROGRAM)
        cls.prefix = cls.prepare()

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)

    def start(self, mode, jobs, limit, *scripts):
        return subprocess.Popen([*self.prefix, sys.executable, mode, str(jobs), str(limit), *scripts], cwd=self.folder,
                                env={**os.environ, "TMPDIR": str(self.folder)}, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def finish(self, program, seconds=60):
        try: out, errors = program.communicate(timeout=seconds)
        except subprocess.TimeoutExpired:
            program.kill()
            program.communicate()
            raise
        self.assertEqual(program.returncode, 0, out + errors)
        self.assertEqual(list(self.folder.glob("*crank*")), [])
        return out.splitlines()

    def run_program(self, *arguments, seconds=60): return self.finish(self.start(*arguments), seconds)

    def test_statuses_output_and_order(self):
        said = self.run_program("pool", 4, 3, "import time; time.sleep(1); print('late', end='')",
                                "import sys; print('abc', end=''); sys.stderr.write('four'); sys.exit(7)",
                                "import sys; sys.exit(len(sys.stdin.read()))")  # its standard input is empty
        self.assertEqual(sorted(said), ["0 0 3 0 true false", "1 7 3 3 false true", "2 0 0 0 false false"])
        self.assertEqual(said[-1], "0 0 3 0 true false")

    def test_the_first_started_comes_first_when_several_have_ended(self):
        # The program waits for the slow one with process.run, while the others end.
        said = self.run_program("two", 2, 9, "pass", "import time; time.sleep(0.7)", "pass", "pass")
        self.assertEqual(said[0], "run 0")
        self.assertEqual(sorted(said[1:3]), ["0 0 0 0 false false", "1 0 0 0 false false"])
        self.assertEqual(said[3:], ["100 0 0 0 false false", "true 0 false"])

    @unittest.skipIf(WINDOWS, "POSIX signals")
    def test_a_child_that_a_signal_kills_and_a_program_that_is_not_there(self):
        said = self.run_program("pool", 3, 9, "import os, signal; os.kill(os.getpid(), signal.SIGKILL)", "print()")
        self.assertEqual(sorted(said), ["0 137 0 0 false false", "1 0 1 0 false false"])
        self.assertEqual(self.run_program("missing", 2, 9), ["0 program not found", "1 program not found", "0"])

    def test_much_output_while_the_parent_does_other_work(self):
        flood = "import os\nfor _ in range(256): os.write(1, b'x' * 4096); os.write(2, b'y' * 4096)"
        for limit, kept, cut in ((10, 10, "true"), (1 << 20, 1 << 20, "false"), ((1 << 64) - 1, 1 << 20, "false")):
            with self.subTest(limit=limit):
                said = self.run_program("two", 1, limit, flood, "import time; time.sleep(0.3)", flood)
                self.assertEqual(said, ["run 0", f"0 0 {kept} {kept} {cut} {cut}", f"100 0 {kept} {kept} {cut} {cut}", "true 0 false"])

    @unittest.skipIf(WINDOWS, "POSIX descriptors")
    def test_no_child_holds_a_descriptor_of_another(self):
        for limit in (100, (1 << 64) - 1):
            said = self.run_program("show", 8, limit, *[OPEN] * 32)
            self.assertEqual([line for line in said if line.startswith("[")], ["[]"] * 32)

    def test_children_die_with_their_owner(self):
        for way, line in (("try", "program not found"), ("fail", "on purpose"), ("end", "left 3")):
            with self.subTest(way=way), socket.create_server(("127.0.0.1", 0)) as server:
                server.settimeout(30)
                report = REPORT.format(port=server.getsockname()[1])
                # The first ends when the others run, which it learns from a file.
                ready = "import os, time\nwhile not os.path.exists('ready'): time.sleep(0.01)"
                program = self.start(way, 0, 50, LEFT if sys.platform == "linux" else "pass", ready, report, report, report)
                lines = []
                try:
                    for _ in range(3):
                        line_of, _ = server.accept()
                        line_of.settimeout(30)
                        self.addCleanup(line_of.close)
                        self.assertEqual(line_of.recv(1), b"x")
                        lines.append(line_of)
                finally: (self.folder / "ready").touch()
                said = self.finish(program)
                (self.folder / "ready").unlink()
                self.assertEqual(said[:3], ["5 0 0 0 false false", line, "run 0"])
                if sys.platform == "linux": self.assertEqual(said[3:], ["[]", "2"])
                for line_of in lines:
                    try: self.assertEqual(line_of.recv(1), b"")
                    except ConnectionResetError: pass


class NativeTests(Programs, unittest.TestCase):
    @classmethod
    def prepare(cls):
        built = subprocess.run([sys.executable, str(ROOT / "crank.py"), "build", str(cls.source), "--target", "native", "-o", str(cls.home / "out")],
                               capture_output=True, text=True, timeout=300)
        assert built.returncode == 0, built.stderr
        return [str(cls.home / "out" / ("program.exe" if WINDOWS else "program"))]

    def test_many_short_children(self):
        said = self.run_program("pool", 4, 9, *["print(1)"] * 100)
        self.assertEqual(sorted(int(line.split()[0]) for line in said), list(range(100)))
        self.assertEqual({line.split(" ", 1)[1] for line in said}, {f"0 {1 + len(os.linesep)} 0 false false"})

    def test_they_run_at_the_same_time(self):
        # Each waits until all four are there, so one after the other would never end.
        meet = ("import os, sys, time\nopen(f'here{os.getpid()}', 'w').close()\n"
                "while sum(n.startswith('here') for n in os.listdir('.')) < 4: time.sleep(0.01)")
        self.assertEqual(len(self.run_program("pool", 4, 9, *[meet] * 4)), 4)


class RefusalTests(unittest.TestCase):
    BODY = "import \"core:process\"\nimport \"core:host\" as host_api\nerror Error { include process.Error }\n"

    def code(self, text):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "main.crk"
            source.write_text(self.BODY + text)
            done = subprocess.run([sys.executable, str(ROOT / "crank.py"), "check", str(source)], capture_output=True, text=True, timeout=120)
            return done.returncode, re.findall(r"error\[(\w+)\]", done.stdout + done.stderr)

    def program(self, right):
        return ("fn main(host: Host) -> Error!void {\n    mut heap = system_allocator()\n"
                "    mut running = try process.children(mut heap)\n    let command = try process.command(mut heap, \"true\")\n"
                f"    try process.start({right}mut running, command, 0, 9)\n    print(process.count(running))\n}}\n")

    def test_start_needs_the_right_to_run_programs(self):
        self.assertEqual(self.code(self.program("host.process, ")), (0, []))
        for right in ("", "host.files, ", "host, "):
            with self.subTest(right=right):
                status, codes = self.code(self.program(right))
                self.assertEqual(status, 1)
                self.assertTrue(codes)

    def test_children_cannot_be_copied_or_made_by_hand(self):
        for line in ("let other = try clone(mut heap, running)", "let other = process.Children { slots: try buffer.reserve(u8, mut heap, 0) }"):
            with self.subTest(line=line):
                status, codes = self.code("fn main() -> Error!void {\n    mut heap = system_allocator()\n    mut running = try process.children(mut heap)\n"
                                          f"    {line}\n    print(process.count(running), process.count(other))\n}}\n")
                self.assertEqual(status, 1)
                self.assertTrue(codes)


if __name__ == "__main__": unittest.main()
