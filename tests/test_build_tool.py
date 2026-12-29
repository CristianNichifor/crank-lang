"""applications/build_tool agrees with a model of it on generated target files."""
from pathlib import Path
import os
import random
import shutil
import subprocess
import sys
import tempfile
import unittest

from applications.build_tool import oracle

ROOT = Path(__file__).resolve().parents[1]
APPLICATION = ROOT / "applications/build_tool"
SOURCES = ["s0", "s1", "dir/s2", "with space"]


def crank(*arguments):
    return subprocess.run([sys.executable, str(ROOT / "crank"), *map(str, arguments)], capture_output=True, text=True, timeout=300)


def random_plan(rng, size):
    """Targets without a mistake, in any order: sorts of sources and of each other's outputs, and groups."""
    targets = []
    for number in range(size):
        needs = rng.sample(targets, rng.randint(0, min(3, len(targets))))
        target = oracle.Target(f"t{number}" if rng.random() < 0.8 else f"t {number}", [need.name for need in needs])
        if rng.random() < 0.85:
            made = [file for need in needs for file in need.outputs]
            target.inputs = rng.sample(SOURCES, rng.randint(1, 2)) + rng.sample(made, rng.randint(0, len(made)))
            target.outputs = [f"o{number}"]
            target.run = ["sort", "-o", f"o{number}", *target.inputs]
        targets.append(target)
    rng.shuffle(targets)
    return targets


def spoil(rng, targets):
    """One random mistake."""
    target, other = rng.choice(targets), rng.choice(targets)
    kind = rng.randrange(8)
    if kind == 0: target.needs.append("nobody")
    elif kind == 1: target.needs.append(other.name)
    elif kind == 2: target.name = other.name
    elif kind == 3: target.inputs.append(rng.choice(["gone", "../s0", "/s0", "./s0", "a//b"]))
    elif kind == 4: target.outputs.append(rng.choice(["../o", *other.outputs]))
    elif kind == 5: target.inputs += other.outputs
    elif kind == 6: target.run = []
    else: target.needs = []


@unittest.skipUnless(os.name == "posix" and all(map(shutil.which, ("clang", "sort", "false"))), "needs clang, sort and false")
class BuildToolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(scratch.cleanup)
        built = crank("build", APPLICATION / "main.crk", "--target", "native", "-o", scratch.name)
        assert built.returncode == 0, built.stderr
        cls.program = Path(scratch.name) / "program"

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.folder = Path(scratch.name)
        (self.folder / "dir").mkdir()

    def run_tool(self, *arguments):
        done = subprocess.run([self.program, *arguments], cwd=self.folder, stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, timeout=60, env={**os.environ, "LC_ALL": "C"})
        return done.returncode, done.stdout, done.stderr

    def write(self, files):
        for name, content in files.items(): (self.folder / name).write_text(content)

    def plan(self, targets, name="build.targets"): (self.folder / name).write_text(oracle.Page(targets).text())

    def test_every_mistake_is_said(self):
        self.write({name: "" for name in SOURCES})
        clean = 0
        for seed in range(300):
            rng = random.Random(seed)
            targets = random_plan(rng, rng.randint(1, 12))
            for _ in range(rng.randint(0, 5)): spoil(rng, targets)
            self.plan(targets)
            expected = oracle.mistakes("build.targets", targets, set(SOURCES))
            clean += not expected
            with self.subTest(seed=seed):
                status, said, errors = self.run_tool("--list")
                self.assertEqual(errors, expected)
                self.assertEqual(status, 2 if expected else 0)
                if not expected: self.assertEqual(said, "".join(t.name + "\n" for t in oracle.ordered(targets, [])))
        self.assertTrue(20 < clean < 200, clean)

    def test_repeated_cycle_edges_keep_the_first_location_in_file_order(self):
        targets = [oracle.Target("a", ["b"]), oracle.Target("b", ["a", "c", "b", "a", "b"]),
                   oracle.Target("c", ["a", "a"])]
        self.plan(targets)
        expected = oracle.mistakes("build.targets", targets, set())
        self.assertEqual(expected.count("targets need each other"), 3)
        self.assertEqual(self.run_tool("--list"), (2, "", expected))

    def test_state_collision_is_refused_before_dispatch_and_repair_keeps_prior_work(self):
        for name in ("build.targets", "dir/custom plan"):
            with self.subTest(name=name):
                state = name + ".state"
                args = ["--file", name] if name != "build.targets" else []
                good = oracle.Target("app", inputs=["source"], outputs=["result"], run=["sort", "-o", "result", "source"])
                self.write({"source": "z\na\n"})
                self.plan([good], name)
                self.assertEqual(self.run_tool(*args), (0, oracle.shown(good), ""))
                saved = (self.folder / state).read_bytes()
                for bad in (oracle.Target("writer", outputs=[state], run=["sort", "-o", state, "source"]),
                            oracle.Target("reader", inputs=[state], run=["sort", state])):
                    self.plan([bad], name)
                    expected = oracle.mistakes(name, [bad], {state})
                    self.assertIn("reserved for build state", expected)
                    for mode in ([], ["--list"], ["--dry-run"], ["--jobs", "2"]):
                        self.assertEqual(self.run_tool(*args, *mode), (2, "", expected))
                        self.assertEqual((self.folder / state).read_bytes(), saved)
                self.plan([good], name)
                self.assertEqual(self.run_tool(*args), (0, "", ""))

    def test_only_what_is_out_of_date_runs(self):
        for seed in range(25):
            rng = random.Random(seed)
            targets = random_plan(rng, rng.randint(2, 12))
            for old in self.folder.glob("*"):
                if old.is_file(): old.unlink()
            model = oracle.Builder({name: f"{name}\n" for name in SOURCES})
            self.write(model.files)
            for step in range(12):
                changed = self.edit(rng, targets, model)
                self.plan(targets)
                names = [t.name for t in rng.sample(targets, rng.randint(1, 2))] if rng.random() < 0.3 else []
                with self.subTest(seed=seed, step=step, changed=changed, names=names):
                    self.assertEqual(self.run_tool("--dry-run", *names)[:2], model.dry_run(targets, names))
                    self.assertEqual(self.run_tool(*names)[:2], model.build(targets, names))
                    for name, content in model.files.items():
                        self.assertEqual((self.folder / name).read_text(), content)

    def test_several_jobs_make_the_same_files(self):
        failures = 0
        for seed in range(25):
            rng = random.Random(seed + 1000)
            targets = random_plan(rng, rng.randint(4, 14))
            for old in self.folder.glob("*"):
                if old.is_file(): old.unlink()
            model = oracle.Builder({name: f"{name}\n" for name in SOURCES})
            self.write(model.files)
            for step in range(8):
                changed = self.edit(rng, targets, model)
                self.plan(targets)
                jobs = rng.choice([2, 3, 8])
                names = [t.name for t in rng.sample(targets, rng.randint(1, 2))] if rng.random() < 0.3 else []
                with self.subTest(seed=seed, step=step, changed=changed, names=names, jobs=jobs):
                    fails = any(line.endswith(": false\n") for line in model.dry_run(targets, names)[1].splitlines(True))
                    status, said, errors = self.run_tool("--jobs", str(jobs), *names)
                    self.assertIsNone(model.follow(targets, names, said, jobs), said)
                    # A command that would fail may be out of the build after all: what it needs came out as before.
                    self.assertEqual(status, int(": false\n" in said), errors)
                    self.assertTrue(fails or not status)
                    failures += status
                    for name, content in model.files.items():
                        self.assertEqual((self.folder / name).read_text(), content)
                    if not status:
                        self.assertEqual(self.run_tool("--jobs", str(jobs), *names), (0, "", ""))
                        self.assertEqual(self.run_tool(*names), (0, "", ""))
        self.assertGreater(failures, 5)

    def test_jobs_run_together_and_never_too_many(self):
        # Each waits until all three have begun, and says how many it saw.
        (self.folder / "meet.py").write_text("""import os, sys, time
me = sys.argv[1]
open('on-' + me, 'w').close()
print('begin', me, flush=True)
def running(): return sum(n.startswith('on-') for n in os.listdir('.'))
until, most = time.time() + 20, 0
while most < 3 and time.time() < until:
    most = running()
    time.sleep(0.01)
print('end', me, most)
print('err', me, file=sys.stderr)
""")
        command = [sys.executable, "-I", "-S", "meet.py"]
        self.plan([oracle.Target(f"t{n}", run=[*command, str(n)]) for n in range(3)] + [oracle.Target("last", ["t0", "t1", "t2"], run=["echo", "done"])])
        status, said, errors = self.run_tool("--jobs", "3")
        self.assertEqual(status, 0, errors)
        lines = [line for line in said.splitlines() if line.startswith(("begin", "end"))]
        order = [line.split()[1] for line in lines[::2]]
        self.assertEqual(sorted(order), ["0", "1", "2"])
        # Whole, one after the other.
        self.assertEqual(lines, [line for me in order for line in (f"begin {me}", f"end {me} 3")])
        self.assertEqual(errors, "".join(f"err {me}\n" for me in order))
        self.assertTrue(said.endswith("last: echo done\ndone\n"), said)

    def test_never_more_than_the_jobs_asked_for(self):
        (self.folder / "count.py").write_text("""import os, sys, time
open('on-' + sys.argv[1], 'w').close()
time.sleep(0.1)
print(sum(n.startswith('on-') for n in os.listdir('.')))
os.unlink('on-' + sys.argv[1])
""")
        count = [sys.executable, "-I", "-S", "count.py"]
        self.plan([oracle.Target(f"t{n}", run=[*count, str(n)]) for n in range(9)])
        status, said, errors = self.run_tool("--jobs", "3")
        self.assertEqual((status, errors), (0, ""))
        seen = [int(line) for line in said.splitlines() if line.isdigit()]
        self.assertEqual(len(seen), 9)
        self.assertLessEqual(max(seen), 3)

    def test_failure_stops_dispatch_and_drains_running_peers(self):
        # Both peers wait for the tool to report the failure before succeeding.
        # This forces the failure to be observed first without ordering them by sleeps.
        self.write({"peer.py": """import pathlib, sys, time
trace = pathlib.Path('diagnostics')
deadline = time.monotonic() + 10
while 'build_tool:' not in trace.read_text():
    if time.monotonic() >= deadline:
        sys.exit('failure was never reported')
    time.sleep(0.01)
name = sys.argv[1]
pathlib.Path(name).write_text(name)
print(name)
"""})
        peers = [
            oracle.Target(name, outputs=[name], run=[sys.executable, "-I", "-S", "peer.py", name])
            for name in ("left", "right")
        ]
        for failed, diagnostic in (
            (oracle.Target("bad", run=["false"]), "bad: the command ended with status 1"),
            (oracle.Target("bad", run=["no-such-program"]), "no-such-program: program not found"),
            (oracle.Target("bad", outputs=["never"], run=["true"]), "never: no such file or directory"),
        ):
            with self.subTest(diagnostic=diagnostic):
                for name in ("left", "right", "build.targets.state"):
                    (self.folder / name).unlink(missing_ok=True)
                blocked = [
                    oracle.Target("after-bad", ["bad"], run=["true"]),
                    oracle.Target("after-peers", ["left", "right"], run=["true"]),
                    oracle.Target("independent", run=["true"]),
                ]
                self.plan([*peers, failed, *blocked])
                with (self.folder / "diagnostics").open("w") as capture:
                    done = subprocess.run(
                        [self.program, "--jobs", "3"], cwd=self.folder, stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE, stderr=capture, text=True, timeout=60,
                        env={**os.environ, "LC_ALL": "C"},
                    )
                self.assertEqual(done.returncode, 1)
                self.assertEqual((self.folder / "diagnostics").read_text(), f"build_tool: {diagnostic}\n")
                self.assertEqual(done.stdout.splitlines()[0], f"bad: {failed.run[0]}")
                self.assertEqual(sorted(done.stdout.splitlines()[2::2]), ["left", "right"])
                self.assertEqual(len(done.stdout.splitlines()), 5)
                for peer in peers:
                    self.assertEqual((self.folder / peer.name).read_text(), peer.name)
                # The successful peers stay fresh, and the failed command is retried.
                self.assertEqual(
                    self.run_tool("--jobs", "3", "left", "right", "bad"),
                    (1, f"bad: {failed.run[0]}\n", f"build_tool: {diagnostic}\n"),
                )
        self.assertEqual([p.name for p in self.folder.glob("*crank-*")], [])

    def edit(self, rng, targets, model):
        made = [t for t in targets if t.outputs]
        kind = rng.choice(["nothing", "source", "same source", "output", "delete", "command", "fail", "repair"])
        if kind == "source": self.put(model, rng.choice(SOURCES), f"{rng.randrange(3)}\n")
        elif kind == "same source": self.put(model, "s0", model.files["s0"])
        elif not made: return "nothing"
        elif kind == "output": self.put(model, rng.choice(made).outputs[0], "spoiled\n")
        elif kind == "delete":
            name = rng.choice(made).outputs[0]
            model.files.pop(name, None)
            (self.folder / name).unlink(missing_ok=True)
        elif kind == "command":
            target = rng.choice(made)
            target.run = ["sort", "-o", target.outputs[0], *reversed(target.run[3:] or target.inputs)]
        elif kind == "fail": rng.choice(made).run = ["false"]
        elif kind == "repair":
            for target in made: target.run = ["sort", "-o", target.outputs[0], *target.inputs]
        return kind

    def put(self, model, name, content):
        model.files[name] = content
        self.write({name: content})

    def test_a_failure_stops_and_keeps_what_was_made(self):
        ask = [sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"]
        self.plan([oracle.Target("a", run=["true"]), oracle.Target("b", ["a"], run=ask), oracle.Target("c", ["b"], run=["true"])])
        status, said, errors = self.run_tool()
        self.assertEqual((status, errors), (1, "err\nbuild_tool: b: the command ended with status 3\n"))
        self.assertTrue(said.startswith("a: true\nb: ") and said.endswith("\nout\n"), said)
        self.assertTrue(self.run_tool()[1].startswith("b: "))
        self.plan([oracle.Target("a", run=["no-such-program"])])
        self.assertEqual(self.run_tool(), (1, "a: no-such-program\n", "build_tool: no-such-program: program not found\n"))
        self.plan([oracle.Target("a", outputs=["never"], run=["true"])])
        self.assertEqual(self.run_tool(), (1, "a: true\n", "build_tool: never: no such file or directory\n"))
        self.assertEqual([p.name for p in self.folder.glob(".crank-*")], [])

    def test_wrong_calls(self):
        for arguments, message in ((["--jobs", "0"], "usage: "), ([], "build.targets: no such file"), (["--file", "../x"], "../x: not a plain path")):
            status, said, errors = self.run_tool(*arguments)
            self.assertEqual((status, said), (2, ""))
            self.assertTrue(errors.startswith("build_tool: " + message), errors)
        self.plan([oracle.Target("a")])
        self.assertEqual(self.run_tool("a", "x", "y"), (2, "", "build_tool: x: there is no such target\nbuild_tool: y: there is no such target\n"))


class BuildToolUnitTests(unittest.TestCase):
    def test_the_tests_in_crank(self):
        for name in ("checks.crk", "options.crk", "plan/words.crk", "plan/digest.crk"):
            with self.subTest(name=name):
                done = crank("test", APPLICATION / name)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


if __name__ == "__main__": unittest.main()
