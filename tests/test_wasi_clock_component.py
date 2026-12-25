"""Build the same monotonic clock world from Crank through both Wasm backends."""
import importlib.util
import unittest

from tests.test_c_exports import CExportTestCase
from tests.test_c_exports_wasm import BACKENDS


CLOCK = "wasi:clocks/monotonic-clock@0.2.3"
POLL = "wasi:io/poll@0.2.3"
SOURCE = '''export extern "C" fn tick(system: Host, nanos: i64) -> i64 {
    let clock = time.monotonic(system)
    let start = time.now(clock)
    time.sleep(clock, time.from_nanos(nanos))
    return time.as_nanos(time.now(clock) - start)
}

export extern "C" fn count(data: []u8) -> usize { return data.len }
'''
READ = SOURCE.replace('    time.sleep(clock, time.from_nanos(nanos))\n', '')
SLEEP = SOURCE.replace('    let start = time.now(clock)\n', '').replace('time.as_nanos(time.now(clock) - start)', 'nanos')


class ClockComponentTests(CExportTestCase):
    def build(self, backend, source, status=0):
        return self.crank("build", self.source(source), "--target", "wasm", "--component",
                          "--wasm-backend", backend, "-o", self.out, status=status)

    def test_wall_clock_is_not_a_monotonic_grant(self):
        wall = SOURCE.replace("time.now(clock) - start", "time.since_epoch(clock)")
        for backend in BACKENDS:
            with self.subTest(backend=backend):
                self.assertIn("E217: this program calls its host for wall_ns,", self.build(backend, wall, status=1))
                self.assertEqual(list(self.out.glob("module.*")), [])

    @unittest.skipUnless(importlib.util.find_spec("wasmtime"), "needs the wasmtime Python bindings")
    def test_clock_imports_and_timer_lifetime(self):
        import wasmtime
        from wasmtime import component
        for backend in BACKENDS:
            for source in (READ, SLEEP, SOURCE):
                with self.subTest(backend=backend, read=source != SLEEP, sleep=source != READ):
                    self.build(backend, source)
                    expected = {CLOCK} if source == READ else {CLOCK, POLL}
                    wit = (self.out / "module.wit").read_text()
                    self.assertEqual({line.strip() for line in wit.splitlines() if "import " in line},
                                     {f"import {name};" for name in expected})
                    engine = wasmtime.Engine()
                    module = component.Component.from_file(engine, str(self.out / "module.component.wasm"))
                    self.assertEqual(set(module.type.imports(engine)), expected)
                    store = wasmtime.Store(engine)
                    store.set_wasi(wasmtime.WasiConfig())
                    linker = component.Linker(engine)
                    with self.assertRaises(wasmtime.WasmtimeError):
                        linker.instantiate(store, module)
                    linker.add_wasip2()
                    instance = linker.instantiate(store, module)
                    tick = instance.get_func(store, "tick")
                    for delay in (-1, 0, 1000000, 1000000):
                        elapsed = tick(store, delay)
                        tick.post_return(store)
                        if source == SLEEP:
                            self.assertEqual(elapsed, delay)
                        else:
                            self.assertGreaterEqual(elapsed, max(0, delay) if source == SOURCE else 0)
                    count = instance.get_func(store, "count")
                    self.assertEqual(count(store, b"abc"), 3)
                    count.post_return(store)
                    store.close()

    @unittest.skipUnless(importlib.util.find_spec("wasmtime"), "needs the wasmtime Python bindings")
    def test_bridge_drops_each_timer_and_refuses_out_of_domain_instant(self):
        import wasmtime
        from crank_lang.backends.shared.wasm_clock_component import _bridge

        engine = wasmtime.Engine()
        store = wasmtime.Store(engine)
        module = wasmtime.Module(engine, _bridge(True, True))
        events = []
        handles = iter((17, 81))

        def start(duration):
            handle = next(handles)
            events.append(("start", duration, handle))
            return handle

        methods = {
            "now": lambda: -1,  # u64::MAX at the canonical boundary
            "start": start,
            "wait": lambda handle: events.append(("wait", handle)),
            "drop": lambda handle: events.append(("drop", handle)),
        }
        imports = [wasmtime.Func(store, item.type, methods[item.name]) for item in module.imports]
        exports = wasmtime.Instance(store, module, imports).exports(store)
        for nanos in (-10, 0, 3, 5):
            exports["sleep_ns"](store, nanos)
        self.assertEqual(events, [("start", 3, 17), ("wait", 17), ("drop", 17),
                                  ("start", 5, 81), ("wait", 81), ("drop", 81)])
        with self.assertRaises(wasmtime.Trap):
            exports["monotonic_ns"](store)
        store.close()
