"""WASI 0.2.3 imports for compiler-generated monotonic clock operations."""
from crank_lang.backends.shared.wasm_binary import Module, call, const, local_get, local_tee, uleb
from crank_lang.backends.shared.wasi_target import wasm_imports
from crank_lang.backends.shared.wasm_component import (
    REALLOC, _lift_exports, _name, _vec, encode_component,
)
from crank_lang.backends.shared.wasm_pollable_component import _PollableComponent
from crank_lang.frontend.export_surface import world_wit

CLOCK = "wasi:clocks/monotonic-clock@0.2.3"
POLL = "wasi:io/poll@0.2.3"


def _bridge(read, sleep):
    """Adapt component clock methods to Crank's core ABI, keeping handles private."""
    module = Module()
    if read:
        now = module.import_function("clock", "now", (), "i64")
    if sleep:
        start = module.import_function("clock", "start", ("i64",), "i32")
        wait = module.import_function("clock", "wait", ("i32",), None)
        drop = module.import_function("clock", "drop", ("i32",), None)
    if read:
        tick = module.declare_function((), "i64", "monotonic_ns")
        # A u64 instant outside Crank's signed domain must never wrap negative.
        module.define_function(tick, ("i64",), call(now) + local_tee(0) + const(0, "i64")
                               + b"\x53\x04\x40\x00\x0b" + local_get(0))  # i64.lt_s; if; unreachable; end
    if sleep:
        delay = module.declare_function(("i64",), None, "sleep_ns")
        # Only positive spans can become unsigned durations. block borrows
        # the timer, then resource.drop consumes exactly that owned handle.
        code = (local_get(0) + const(0, "i64") + b"\x55\x04\x40"  # i64.gt_s; if
                + local_get(0) + call(start) + local_tee(1) + call(wait)
                + local_get(1) + call(drop) + b"\x0b")
        module.define_function(delay, ("i32",), code)
    return module.encode()


def build_component(binary, world):
    """Build only from a compiler-produced module. No arbitrary host imports."""
    imports = wasm_imports(binary)
    if not imports:
        return encode_component(binary, world.exports), world_wit(world)
    if others := sorted({name for module, name in imports if (module, name) not in (("env", "monotonic_ns"), ("env", "sleep_ns"))}):
        raise ValueError(f"E217: this program calls its host for {', '.join(others)}, and a component has only the monotonic clock: "
                         "leave print, files, network and other host calls out of it, or build a module without --component")
    read = ("env", "monotonic_ns") in imports
    sleep = ("env", "sleep_ns") in imports
    component = _PollableComponent(blocking=sleep, poll=sleep)
    clock = component.clock(read=read)
    if read:
        component.bind(clock, "now", "now")
    if sleep:
        component.bind(clock, "subscribe-duration", "start")
        component.bind(component.poll, "[method]pollable.block", "wait")
    for index in range(component.funcs):
        component.add("canon", b"\x01\0" + uleb(index) + _vec([]))
    if sleep:
        component.add("canon", b"\x03" + uleb(component.pollable))
        component.bindings.append("drop")
    env = component._instantiate_guest(_bridge(read, sleep), "clock", component.bindings, 0)
    component.add("core module", bytes(binary))
    component.add("core instance", b"\0" + uleb(1) + _vec([_name("env") + b"\x12" + uleb(env)]))
    wrapped = _lift_exports(component, world.exports, "memory", REALLOC, env + 1, len(component.bindings))
    return wrapped, world_wit(world, imports=(POLL, CLOCK) if sleep else (CLOCK,))
