"""Parallel parsing must be invisible: same program, same diagnostic, same later passes, no process left."""
import importlib.util
import os
from pathlib import Path
import signal
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from fresh_process import FreshProcessCase
from crank_lang.frontend.frontend import Fault, Node, Token
from crank_lang.frontend.modules import ModuleLoader, _parse_module
from crank_lang.incremental import parallel_parse
from crank_lang.incremental.parallel_parse import ParallelParse, Unsupported, decode, encode, scout
from crank_lang.ir import parallel_verify
from crank_lang.support import parallel_budget

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("bench_parallel_parse", ROOT / "tools/bench/parallel_parse.py")
bench = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bench)

linux = unittest.skipUnless(sys.platform == "linux", "The parallel parser works on Linux only")
forks = unittest.skipUnless(hasattr(os, "fork") and sys.platform != "darwin", "workers are forked")


def latches(): return [latch[0] for latch in parallel_parse._LATCHES]


def outcome(entry, parses=None, **options):
    """What a load gives: the program or the fault, and all that later passes read of the loader."""
    for latch in parallel_parse._LATCHES: latch[0] = False
    loader = ModuleLoader(parse_cache=parses, **options)
    try: program, fault = loader.discover(entry), None
    except Fault as error:
        found = error.diagnostic
        program, fault = None, (found.issue(), found.token, found.notes)
    return program, (fault, list(loader.sources.items()), [str(path) for path in loader.modules], loader.imports, latches())


class Case(FreshProcessCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        held = latches()
        def restore():
            for latch, value in zip(parallel_parse._LATCHES, held): latch[0] = value
        self.addCleanup(restore)

    def write(self, name, source):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
        return path

    def parses(self, entry, workers=2, *, remote=False, **options):
        """A parser with workers whatever the CPUs here; remote keeps this process from parsing ahead."""
        with bench.forced(workers), patch.object(parallel_parse, "LEAD", 0 if remote else parallel_parse.LEAD):
            parses = ParallelParse(entry, workers=workers, min_bytes=0, **options)
        self.addCleanup(parses.close)
        if remote:  # the workers have forked with the real ones
            def claimed(first):
                # Wait until a worker has begun it, or none is left.
                while not parses._table[parallel_parse._ASKED.size + first] and parses._streams: parses._receive(0.01)
            parses._claim = claimed
            parses._sooner_here = lambda number: False
        return parses

    def assert_same(self, entry, **options):
        """Serial, with the work shared, and with every guessed module parsed by a worker."""
        program, expected = outcome(entry)
        for remote in (False, True):
            with self.subTest(remote=remote), self.parses(entry, remote=remote, **options) as parses:
                found, state = outcome(entry, parses)
                self.assertEqual(state, expected)
                self.assertIsNone(bench.difference(program, found))
        return expected[0], parses


@linux
class TransportTests(Case):
    def test_every_shipped_tree_survives_with_its_sharing_and_key_order(self):
        count = 0
        for folder in ("core", "base", "applications", "crank_lang/frontend/compiler_enums"):
            for path in sorted((ROOT / folder).rglob("*.crk")):
                tree = _parse_module(path, path.read_text())
                self.assertIsNone(bench.difference(tree, decode(encode(tree))), path)
                count += 1
        self.assertGreater(count, 100)

    def test_shared_and_cyclic_parts_stay_one_object(self):
        token = Token("id", "a", 0, 1, 1, 1, "f")
        shared = []
        left, right = Node("fn", token, "a", shared), Node("fn", token, "b", shared)
        program = Node("program", token, None, [left, right, 7], {"z": left, "a": (shared, ("x", 1)), "n": None})
        left.attrs["parent"] = program
        copy = decode(encode(program))
        self.assertIsNone(bench.difference(program, copy))
        copy.children[0].children.append(right)
        self.assertEqual(len(copy.children[1].children), 1)
        self.assertEqual(shared, [])

    def test_an_unknown_value_is_refused_and_not_approximated(self):
        token = Token("id", "a", 0, 1, 1, 1, "f")
        extra = Node("name", token)
        extra.note = 1
        for tree in (Node("name", token, {1, 2}), Node("name", token, object()), Node("name", token, 1 + 2j), extra,
                     Node("name", token, attrs={(1, 2): 3})):
            with self.subTest(tree=tree), self.assertRaises(Unsupported): encode(tree)

    def test_the_comparison_sees_sharing_order_and_type(self):
        a, b = [], []
        for left, right in (([a, a], [a, b]), ({"a": 1, "b": 2}, {"b": 2, "a": 1}), ([1], [True]), ((1,), [1])):
            self.assertIsNotNone(bench.difference(left, right))


@forks
@linux
class LoadTests(Case):
    def test_real_projects_load_the_same_program(self):
        for name in ("kv", "config_check", "crank_http"):
            with self.subTest(name=name):
                fault, parses = self.assert_same(ROOT / "applications" / name / "main.crk")
                self.assertIsNone(fault)
                self.assertGreater(parses.remote, 15)
                self.assertLessEqual(parses.serial, 1)  # the enum file of a builtin has no import line

    def test_emitted_c_and_direct_wasm_are_identical(self):
        for name, found in bench.artifacts(ROOT / "applications/mini_lang/main.crk", 2).items():
            with self.subTest(name=name):
                self.assertEqual(found["status"], 0)
                self.assertTrue(found["same"])
                self.assertTrue(found["files"])

    def test_the_first_fault_in_serial_order_wins(self):
        good = "export fn b() -> i32 { return 1 }\n"
        main = "import a.{a}\nimport b.{b}\nfn main() { print(a() + b()) }\n"
        broken = "export fn a() -> i32 { return ( }\n"
        cases = {
            "syntax in both": (main, broken, "export fn b( -> i32 {}\n", "E002"),
            "syntax in the last": (main, good.replace("b()", "a()"), "export fn b( -> i32 {}\n", "E002"),
            "reserved name": (main, "export fn a() -> i32 { let m1__x = 1\n return m1__x }\n", broken, "E207"),
            "not exported": (main, "fn a() -> i32 { return 1 }\n", good, "E204"),
            "missing before syntax": ("import gone.{x}\n" + main, broken, good, "E202"),
            "syntax in the entry": (main + "fn (\n", broken, good, "E002"),
            "cycle": (main, "import b.{b}\n" + good.replace("b()", "a()"), "import a.{a}\n" + good, "E201"),
            "unknown collection": ('import "nowhere:x"\n' + main, broken, good, "E291"),
        }
        for name, (entry, a, b, code) in cases.items():
            with self.subTest(name=name):
                self.write("a.crk", a)
                self.write("b.crk", b)
                fault, _ = self.assert_same(self.write("main.crk", entry))
                self.assertEqual(fault[0]["code"], code)

    def test_checker_diagnostics_are_those_of_a_serial_load(self):
        self.write("a.crk", "export fn a() -> i32 { return true }\n")
        self.write("b.crk", "export fn b() -> bool { return 3 }\n")
        entry = self.write("main.crk", "import a.{a}\nimport b.{b}\nfn main() { print(a()) \n print(b() + 1) }\n")
        expected = ModuleLoader().load(entry)[2]
        with self.parses(entry, remote=True) as parses: found = ModuleLoader(parse_cache=parses).load(entry)[2]
        self.assertTrue(expected)
        self.assertEqual([(d.issue(), d.token) for d in found], [(d.issue(), d.token) for d in expected])

    def test_nesting_is_refused_exactly_where_the_serial_parse_refuses_it(self):
        entry = self.write("main.crk", "import deep.{f}\nfn main() { print(f()) }\n")
        codes = set()
        # Find the last depth that the serial path accepts here, then look at both sides of it.
        def accepted(depth):
            self.write("deep.crk", f"export fn f() -> i32 {{ return {'(' * depth}1{')' * depth} }}\n")
            return outcome(entry)[1][0] is None
        low, high = 1, 2000
        while high - low > 1:
            middle = (low + high) // 2
            low, high = (middle, high) if accepted(middle) else (low, middle)
        for depth in (low // 4, low // 2, *range(low - 3, low + 4), 2000):
            self.write("deep.crk", f"export fn f() -> i32 {{ return {'(' * depth}1{')' * depth} }}\n")
            with self.subTest(depth=depth):
                fault, _ = self.assert_same(entry)
                codes.add(fault and fault[0]["code"])
        self.assertEqual(codes, {None, "E003"})

    def test_a_long_chain_of_imports_ends_where_the_serial_one_does(self):
        codes = []
        for length in (100, 140):
            for at in range(length):
                self.write(f"m{at}.crk", f"import m{at + 1}.{{f{at + 1}}}\nexport fn f{at}() -> i32 {{ return f{at + 1}() }}\n")
            self.write(f"m{length}.crk", f"export fn f{length}() -> i32 {{ return 1 }}\n")
            with self.subTest(length=length):
                fault, _ = self.assert_same(self.write("main.crk", "import m0.{f0}\nfn main() { print(f0()) }\n"))
                codes.append(fault and fault[0]["code"])
        self.assertEqual(codes[1], "E201")

    def test_a_tree_is_not_handed_out_without_the_frames_of_its_parse(self):
        entry = self.write("main.crk", "import a.{a}\nfn main() { a() }\n")
        path = self.write("a.crk", "export fn a() {}\n")
        parses = self.parses(entry, remote=True)
        limit = sys.getrecursionlimit()
        try:
            sys.setrecursionlimit(parallel_parse._depth() + parallel_parse.FRAMES)
            tree = parses.parse(path, path.read_text())
        finally: sys.setrecursionlimit(limit)
        self.assertEqual((parses.remote, parses.serial), (0, 1))
        self.assertIsNone(bench.difference(tree, _parse_module(path, path.read_text())))

    def test_documentation_and_identities_keep_their_own_parse(self):
        self.write("a.crk", "/// One.\nexport fn a() {}\n")
        entry = self.write("main.crk", "import a.{a}\n/// Entry.\nfn main() { a() }\n")
        for options in ({"item_docs": True}, {"stable_identities": True}, {"item_docs": True, "stable_identities": True}):
            with self.subTest(options=options), self.parses(entry) as parses:
                serial, parallel = ModuleLoader(**options), ModuleLoader(parse_cache=parses, **options)
                self.assertIsNone(bench.difference(serial.discover(entry), parallel.discover(entry)))
                self.assertIsNone(bench.difference(serial.item_docs, parallel.item_docs))
                self.assertEqual(serial.module_identities, parallel.module_identities)


@forks
@linux
class SideEffectTests(Case):
    FORMS = {"task": "import \"core:time\"\nexport fn f(at: time.Duration) {}\n",
             "text": "error E { A = \"a\" }\nexport fn f(e: E) -> str { return error_name(e) }\n",
             "include": "error A { One = \"1\" }\nerror B { include A, Two = \"2\" }\nexport fn f() {}\n",
             "escaping": "export fn f(g: own fn(i32) -> i32) {}\n"}

    def test_each_form_a_worker_parsed_is_known_here(self):
        for at, (name, source) in enumerate(self.FORMS.items()):
            with self.subTest(name=name):
                path = self.write("lib.crk", source)
                entry = self.write("main.crk", "import lib.{f}\nfn main() {}\n")
                parses = self.parses(entry, remote=True)
                for latch in parallel_parse._LATCHES: latch[0] = False
                parses.parse(entry, entry.read_text())
                self.assertEqual(latches(), [False] * 4)  # lib.crk is parsed or not: nobody has asked for it
                parses.parse(path, path.read_text())
                self.assertEqual(parses.remote, 2)
                found = latches()
                self.assertTrue(found[at])
                for latch in parallel_parse._LATCHES: latch[0] = False
                _parse_module(path, path.read_text())
                self.assertEqual(found, latches())

    def test_all_latches_of_the_parser_are_listed(self):
        from crank_lang.frontend import frontend
        names = {name for name in vars(frontend) if name.endswith("_PARSED")}
        self.assertEqual({id(getattr(frontend, name)) for name in names}, {id(latch) for latch in parallel_parse._LATCHES})

    def test_a_parse_nobody_asked_for_leaves_no_trace(self):
        path = self.write("lib.crk", self.FORMS["text"] + "export fn (\n")
        for held in (False, True):
            for latch in parallel_parse._LATCHES: latch[0] = held
            limit = sys.getrecursionlimit()
            self.assertEqual(parallel_parse._speculate(path, path.read_text()), (None, 0))
            self.assertEqual((latches(), sys.getrecursionlimit()), ([held] * 4, limit))

    def test_no_error_of_a_parse_nobody_asked_for_escapes(self):
        path = self.write("lib.crk", f"export fn z() -> i64 {{ return {'9' * 5000} }}\n")
        with self.assertRaises(ValueError) as raised: _parse_module(path, path.read_text())
        self.assertNotIsInstance(raised.exception, Fault)  # the parser itself has no diagnostic for it
        self.assertEqual(parallel_parse._speculate(path, path.read_text()), (None, 0))

    def test_an_error_ahead_of_the_loader_does_not_replace_the_first_one(self):
        self.write("z.crk", f"export fn z() -> i64 {{ return {'9' * 5000} }}\n")
        entry = self.write("main.crk", "import a.{a}\nimport z.{z}\nfn main() {}\n")
        def work(parses, writer, memory, share):
            # Hold a.crk, so that the loader has to look ahead at z.crk meanwhile.
            number = parses._claim(share=share)
            until = time.monotonic() + 30
            claimed = parallel_parse._ASKED.size + 2
            while parses._table[claimed] != parallel_parse.LOADER and time.monotonic() < until: time.sleep(0.001)
            os.write(writer, parallel_parse._FRAME.pack(number, 0, 0, 0))
        for source, expected in (("export fn a( {}\n", Fault), ("export fn a() {}\n", ValueError)):
            self.write("a.crk", source)
            with self.subTest(expected=expected), patch.object(ParallelParse, "_work", work), \
                 patch.object(parallel_parse, "LEAD", 1), self.parses(entry, workers=1) as parses:
                self.assertEqual([path.name for path, _ in parses._jobs], ["main.crk", "a.crk", "z.crk"])
                while not parses._table[parallel_parse._ASKED.size + 1]: time.sleep(0.001)
                with self.assertRaises(expected) as raised: ModuleLoader(parse_cache=parses).discover(entry)
                with self.assertRaises(expected) as serial: ModuleLoader().discover(entry)
                self.assertEqual(str(raised.exception), str(serial.exception))
                self.assertEqual(parses._table[parallel_parse._ASKED.size + 2], parallel_parse.LOADER)  # z.crk was tried

    def test_text_changed_after_the_scout_is_parsed_again(self):
        path = self.write("a.crk", "export fn a() -> i32 { return 1 }\n")
        entry = self.write("main.crk", "import a.{a}\nfn main() { print(a()) }\n")
        with self.parses(entry, remote=True) as parses:
            path.write_text("export fn a() -> i32 { return 2 }\n")
            found, state = outcome(entry, parses)
        program, expected = outcome(entry)
        self.assertEqual(state, expected)
        self.assertIsNone(bench.difference(program, found))
        self.assertEqual((parses.remote, parses.serial), (1, 1))

    def test_a_tree_is_handed_out_once(self):
        entry = self.write("main.crk", "import a.{a}\nfn main() { a() }\n")
        self.write("a.crk", "export fn a() {}\n")
        with self.parses(entry, remote=True) as parses:
            first, second = (parses.parse(entry, entry.read_text()) for _ in range(2))
            first.children.clear()
            self.assertEqual(len(second.children), 2)


@forks
@linux
class ProcessTests(Case):
    ENTRY = ROOT / "applications/mini_lang/main.crk"

    def test_dead_workers_cost_time_and_nothing_else(self):
        program, expected = outcome(self.ENTRY)
        for remote in (False, True):
            with self.subTest(remote=remote), self.parses(self.ENTRY, remote=remote) as parses:
                for child in parses._children: os.kill(child, 9)
                found, state = outcome(self.ENTRY, parses)
                self.assertEqual(state, expected)
                self.assertIsNone(bench.difference(program, found))

    def assert_recovers(self, parses):
        """The serial program within the limits of the test, and no process left."""
        children, started = list(parses._children), time.monotonic()
        with parses: found, state = outcome(self.ENTRY, parses)
        self.assertLess(time.monotonic() - started, 30)
        for child in children:
            with self.assertRaises(ChildProcessError): os.waitpid(child, os.WNOHANG)
        program, expected = outcome(self.ENTRY)
        self.assertEqual(state, expected)
        self.assertIsNone(bench.difference(program, found))

    def test_a_worker_stopped_in_a_module_is_given_up(self):
        real, parent = parallel_parse._speculate, os.getpid()
        def stop(path, source):
            if os.getpid() != parent: os.kill(os.getpid(), signal.SIGSTOP)
            return real(path, source)
        for remote in (False, True):
            with self.subTest(remote=remote), patch.object(parallel_budget, "STALL_SECONDS", 0.3), \
                 patch.object(parallel_parse, "_speculate", stop):
                parses = self.parses(self.ENTRY, remote=remote)
                time.sleep(0.2)  # both hold a module by now
                self.assert_recovers(parses)
                self.assertEqual(parses.remote, 0)

    def test_a_worker_stopped_with_the_claim_lock_is_given_up(self):
        import fcntl
        real, parent = fcntl.lockf, os.getpid()
        def stop(file, operation):
            real(file, operation)
            if os.getpid() != parent and operation & fcntl.LOCK_EX: os.kill(os.getpid(), signal.SIGSTOP)
        with patch.object(parallel_budget, "STALL_SECONDS", 0.3), patch.object(fcntl, "lockf", stop):
            parses = self.parses(self.ENTRY)
            time.sleep(0.2)
            self.assert_recovers(parses)
        self.assertEqual((parses.remote, parses.workers), (0, 0))

    def test_a_slow_worker_is_not_given_up(self):
        real, parent, busy = parallel_parse._speculate, os.getpid(), []
        def slow(path, source):
            if os.getpid() != parent and not busy:
                busy.append(1)
                end = time.process_time() + 2
                while time.process_time() < end: pass
            return real(path, source)
        with patch.object(parallel_budget, "STALL_SECONDS", 0.5), patch.object(parallel_parse, "_speculate", slow):
            parses = self.parses(self.ENTRY, remote=True)
            self.assert_recovers(parses)
        # The enum file of a builtin has no import line, so no worker knows of it.
        self.assertGreater(parses.remote, 0)
        self.assertLessEqual(parses.serial, 1)

    def test_a_worker_ends_when_its_loader_is_gone(self):
        # Its pipe has no reader then, which it only notices if it holds no reading end itself.
        held = []
        def work(parses, writer, memory, share):
            ends = [name for name in os.listdir("/proc/self/fd") if os.path.lexists(f"/proc/self/fd/{name}")
                    and os.readlink(f"/proc/self/fd/{name}") == os.readlink(f"/proc/self/fd/{writer}")]
            os.write(writer, parallel_parse._FRAME.pack(len(ends), 0, 0, 0))
        with patch.object(ParallelParse, "_work", work), self.parses(self.ENTRY) as parses:
            for reader in parses._streams: held.append(parallel_parse._FRAME.unpack(os.read(reader, 64))[0])
        self.assertEqual(held, [1, 1])

    def test_no_process_or_descriptor_is_left(self):
        def descriptors(): return sorted(os.listdir("/proc/self/fd")) if os.path.isdir("/proc/self/fd") else []
        self.write("a.crk", "export fn a( {}\n")
        broken = self.write("main.crk", "import a.{a}\nfn main() { a() }\n")
        before = descriptors()
        for entry in (self.ENTRY, broken):
            with self.parses(entry) as parses:
                children = list(parses._children)
                self.assertEqual(len(children), min(2, len(scout(entry)) - 1))
                outcome(entry, parses)
            parses.close()
            for child in children:
                with self.assertRaises(ChildProcessError): os.waitpid(child, os.WNOHANG)
        self.assertEqual(descriptors(), before)

    def test_each_module_is_claimed_once_ahead_of_the_loader_and_large_ones_are_left(self):
        for at in range(40): self.write(f"m{at:02}.crk", f"export fn f{at}() {{}}\n" + "// x\n" * (30_000 if at == 7 else 1))
        entry = self.write("main.crk", "".join(f"import m{at:02}.{{f{at}}}\n" for at in range(40)) + "fn main() {}\n")
        def work(parses, writer, memory, share):
            while (number := parses._claim(share=share)) is not None:
                os.write(writer, parallel_parse._FRAME.pack(number, os.getpid(), 0, 0))
        claims = []
        with patch.object(ParallelParse, "_work", work), self.parses(entry, workers=4) as parses:
            large = next(at for at, (path, _) in enumerate(parses._jobs) if path.name == "m07.crk")
            for reader in parses._streams:
                while data := os.read(reader, 4096): claims += [row[0] for row in parallel_parse._FRAME.iter_unpack(data)]
            self.assertEqual(sorted(claims), [at for at in range(parallel_parse.LEAD, 41) if at != large])
            self.assertEqual([parses._claim(0) for _ in range(4)], [0, 1, large, None])

    def test_every_schedule_gives_the_serial_program(self):
        for at in range(12):
            self.write(f"m{at}.crk", "".join(f"export fn f{at}_{n}(x: i32) -> i32 {{ return x + {n} }}\n" for n in range(1500 if at == 5 else 20)))
        source = "".join(f"import m{at}.{{f{at}_0}}\n" for at in range(12)) + "fn main() {}\n"
        entry = self.write("main.crk", source)
        program, expected = outcome(entry)
        for workers in (1, 2, 4):
            for space, sooner in ((None, None), ((64, 0), None), (None, True), (None, False)):
                with self.subTest(workers=workers, space=space, sooner=sooner), \
                     patch.object(parallel_parse, "TREE_SPACE", space or parallel_parse.TREE_SPACE), \
                     self.parses(entry, workers=workers) as parses:
                    if sooner is not None: parses._sooner_here = lambda number: sooner
                    found, state = outcome(entry, parses)
                    self.assertEqual(state, expected)
                    self.assertIsNone(bench.difference(program, found))
                    if space: self.assertEqual(parses.remote, 0)  # no tree fits

    def test_a_refused_fork_parses_serially(self):
        with patch.object(parallel_parse.os, "fork", side_effect=BlockingIOError):
            parses = self.parses(self.ENTRY)
        self.assertEqual(parses.workers, 0)
        self.assertEqual(outcome(self.ENTRY, parses)[1], outcome(self.ENTRY)[1])

    def test_the_build_checks_without_workers_or_cache(self):
        from crank_lang.frontend import modules
        check, seen = ModuleLoader.check, []
        def checked(loader, *args, **options):
            with self.assertRaises(ChildProcessError): os.waitpid(-1, os.WNOHANG)
            seen.append(loader.parse_cache)
            return check(loader, *args, **options)
        with bench.forced(2), patch.object(ModuleLoader, "check", checked), \
             patch.object(ParallelParse.__init__, "__kwdefaults__", {**ParallelParse.__init__.__kwdefaults__, "min_bytes": 0}), \
             patch.object(os, "fork", side_effect=os.fork) as fork:
            _, diagnostics, sources = modules._compile_path_owned(self.ENTRY, compiler_jobs=3)
        self.assertEqual((fork.call_count, seen, diagnostics), (2, [None], []))
        self.assertEqual(sources, modules._compile_path_owned(self.ENTRY)[2])

    def test_a_scout_that_fails_leaves_everything_to_the_loader(self):
        with patch.object(parallel_parse, "scout", side_effect=TypeError): parses = self.parses(self.ENTRY)
        self.assertEqual(parses.workers, 0)
        self.assertEqual(outcome(self.ENTRY, parses)[1], outcome(self.ENTRY)[1])

    def test_workers_stay_within_the_modules_the_size_and_the_cpus(self):
        with bench.forced(8):
            self.assertEqual(self.parses(self.write("one.crk", "fn main() {}\n"), 8).workers, 0)
            small = ParallelParse(self.ENTRY, workers=2)
            self.addCleanup(small.close)
            self.assertEqual(small.workers, 0)
        with patch.object(parallel_verify, "cpu_quota", return_value=None), \
             patch.object(parallel_parse.os, "sched_getaffinity", return_value=set(range(4)), create=True):
            self.assertEqual([parallel_parse.usable_workers(wanted) for wanted in (0, 2, 99)], [0, 2, 3])
            for quota, expected in ((1.0, 0), (1.9, 0), (2.5, 1), (16.0, 3)):
                with patch.object(parallel_verify, "cpu_quota", return_value=quota):
                    self.assertEqual(parallel_parse.usable_workers(99), expected)
            stop = threading.Event()
            thread = threading.Thread(target=stop.wait)
            thread.start()
            try: self.assertEqual(parallel_parse.usable_workers(2), 0)
            finally:
                stop.set()
                thread.join()

    def test_arguments_are_checked(self):
        for options in ({"workers": -1}, {"workers": True}, {"min_bytes": -1}, {"min_bytes": 1.5}):
            with self.subTest(options=options), self.assertRaises(ValueError): ParallelParse(self.ENTRY, **options)


if __name__ == "__main__": unittest.main()
