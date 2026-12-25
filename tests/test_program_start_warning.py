"""W300: a parallel scope whose tasks all start a program cannot run any of them beside another."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PROGRAM = '''import "core:byte_builder"
import "core:host" as host_api
import "core:process"

error Failure { include process.Error, include host_api.Error, include task.Error }

fn once(access: ref host_api.ProcessAccess) -> Failure!i32 {
    mut heap = system_allocator()
    let command = try process.command(mut heap, "true")
    mut output = try byte_builder.new(mut heap)
    mut errors = try byte_builder.new(mut heap)
    return try process.run(access, command, mut output, mut errors)
}

// Starts a program two calls away, after something else that keeps it on the caller.
fn talks(access: ref host_api.ProcessAccess) -> Failure!i32 {
    print("before")
    return try once(access)
}

fn seen(access: ref host_api.ProcessAccess) -> Failure!i32 {
    mut heap = system_allocator()
    let command = try process.command(mut heap, "true")
    return try process.run_inherit(access, command)
}

fn says(access: ref host_api.ProcessAccess) -> Failure!i32 {
    print("only output")
    return 0
}

fn main(host: Host) -> Failure!void {
    try task_scope group = task.scope(EXECUTOR, task.Policy.POLICY) {
        BODY
    }
}
'''


class ProgramStartWarningTests(unittest.TestCase):
    def warnings(self, body, executor="task.parallel(host)", policy="join_all", command="check"):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "main.crk"
            source.write_text(PROGRAM.replace("EXECUTOR", executor).replace("POLICY", policy).replace("BODY", "\n        ".join(body)))
            extra = ["-o", str(Path(folder) / "out"), "--target", "native"] if command == "build" else []
            done = subprocess.run([sys.executable, str(ROOT / "crank.py"), command, str(source), *extra], capture_output=True, text=True, timeout=120)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            return [line.split("main.crk:", 1)[1] for line in (done.stdout + done.stderr).splitlines() if "W300" in line]

    def spawns(self, *names):
        return [f"let t{at} = try spawn group, {name}" for at, name in enumerate(names)]

    def test_one_warning_at_the_first_spawn(self):
        for command in ("check", "build"):
            with self.subTest(command=command):
                found = self.warnings(self.spawns("once(host.process)", "talks(host.process)"), command=command)
                self.assertEqual(found, ["34:39: warning[W300]: no task of this scope can run beside another: "
                                         "each starts a program (process.run) and runs on the caller"])
        self.assertEqual(len(self.warnings(self.spawns("once(host.process)", "once(host.process)"), policy="fail_fast")), 1)
        self.assertEqual(len(self.warnings(self.spawns("seen(host.process)", "once(host.process)"))), 1)

    def test_no_warning_unless_every_task_starts_a_program(self):
        command = "once(host.process)"
        for body in (self.spawns(command), self.spawns(command, "says(host.process)"), self.spawns("says(host.process)", "says(host.process)")):
            with self.subTest(body=body): self.assertEqual(self.warnings(body), [])
        self.assertEqual(self.warnings(self.spawns(command, command), executor="task.sequential()"), [])


if __name__ == "__main__": unittest.main()
