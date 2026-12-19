"""Run the real WASI 0.2 input/deadline probe with a pipe supplied by the test."""
from pathlib import Path
import sys

import wasmtime
from wasmtime import component


engine = wasmtime.Engine()
linker = component.Linker(engine)
linker.add_wasip2()
store = wasmtime.Store(engine)
config = wasmtime.WasiConfig()
config.inherit_stdin()
store.set_wasi(config)
fixture = Path(__file__).parents[1] / 'fixtures/wasi-pollable-input.wat'
loaded = component.Component(engine, wasmtime.wat2wasm(fixture.read_text(encoding='utf-8')))
run = linker.instantiate(store, loaded).get_func(store, 'run')
for _ in range(3):
    print(run(store, int(sys.argv[1]), '--read' in sys.argv))
    run.post_return(store)
