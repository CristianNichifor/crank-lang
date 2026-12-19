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
mode = sys.argv[2]
if mode in ('--binary', '--chunks', '--fill'):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from tools.checks.wasm_input_component import encode_chunk_reader, encode_fill_reader, encode_input, input_guest
    if mode == '--fill':
        binary = encode_fill_reader()
    elif mode == '--chunks':
        binary = encode_chunk_reader()
    else:
        binary = encode_input(input_guest())
else:
    fixture = Path(__file__).parents[1] / 'fixtures/wasi-pollable-input.wat'
    binary = wasmtime.wat2wasm(fixture.read_text(encoding='utf-8'))
loaded = component.Component(engine, binary)
run = linker.instantiate(store, loaded).get_func(store, 'run')
if mode in ('--chunks', '--fill'):
    arguments = list(map(int, sys.argv[3:]))
else:
    arguments = ['--read' in sys.argv] * 3

results = []
for argument in arguments:
    results.append(run(store, int(sys.argv[1]), argument))
    run.post_return(store)
# Keep all returned lists alive until after the scratch area has been reused.
for result in results:
    if mode == '--fill':
        print(result.status, result.data.hex(), sep=':')
    else:
        print(result.hex() if isinstance(result, bytes) else result)
