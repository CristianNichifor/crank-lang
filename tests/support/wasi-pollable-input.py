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
if '--binary' in sys.argv:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from tools.checks.wasm_input_component import encode_input, input_guest
    binary = encode_input(input_guest())
else:
    fixture = Path(__file__).parents[1] / 'fixtures/wasi-pollable-input.wat'
    binary = wasmtime.wat2wasm(fixture.read_text(encoding='utf-8'))
loaded = component.Component(engine, binary)
run = linker.instantiate(store, loaded).get_func(store, 'run')
for _ in range(3):
    print(run(store, int(sys.argv[1]), '--read' in sys.argv))
    run.post_return(store)
