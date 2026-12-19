# Borrowed dispatch

Use `crank build --borrowed-dispatch TRAIT=RECORD[,RECORD...]` to lower
selected trait calls through typed function values. Omit the option for
ordinary static calls. Each build accepts one trait and a list of distinct
plain record names. The source still uses ordinary trait calls.

## Command line

Build the [example](../../tests/fixtures/borrowed-dispatch-errors.crk)
for native and Clang Wasm, then build it again for Direct Wasm.

```sh
./crank build tests/fixtures/borrowed-dispatch-errors.crk --target both \
  --borrowed-dispatch Track=Counter,Ledger --build-facts -o outputs/track
./crank build tests/fixtures/borrowed-dispatch-errors.crk --target wasm \
  --wasm-backend direct --borrowed-dispatch Track=Counter,Ledger \
  --build-facts -o outputs/track-direct
node runtime/js/wasm-call.mjs outputs/track
node runtime/js/wasm-call.mjs outputs/track-direct
```

With `--build-facts`, the `borrowed_dispatch` field of `build.json` records
the trait and records selected for this build. Selecting only `Track=Counter`
leaves calls on `Ledger` static. The option applies only to `build`.

## Python API

The Python compiler API can lower ordinary trait calls through typed function
values. Pass a `BorrowedDispatch` selection to `crank_lang.ir.ir.lower` or
`lower_with_native_evidence`. Omitting the option keeps static dispatch. The
selection applies to one lowering of a checked program. It leaves the checker
available for another lowering.

Run this example from the repository root with Clang and Node on the path.
The [input program](../../tests/fixtures/borrowed-dispatch-errors.crk) uses
ordinary Crank trait calls, including a method that replaces its receiver and
then fails. The interpreter, native executable and both Wasm modules run the
same lowered program.

```python
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from crank_lang.backends.c.backend import build
from crank_lang.backends.c.native_build import host_target
from crank_lang.backends.direct_wasm.direct_wasm import build as build_direct
from crank_lang.frontend.modules import compile_path
from crank_lang.interpreter.runtime import Interpreter
from crank_lang.ir.ir import BorrowedDispatch, lower

source = Path("tests/fixtures/borrowed-dispatch-errors.crk")
_, checker, diagnostics, _ = compile_path(source)
if diagnostics:
    raise ValueError(diagnostics)

selection = BorrowedDispatch("Track", ("Counter", "Ledger"))
ir = lower(checker, borrowed_dispatch=selection)
Interpreter(ir).run()
with TemporaryDirectory() as work:
    clang, direct = Path(work) / "clang", Path(work) / "direct"
    build(ir, clang)
    build_direct(ir, direct)
    subprocess.run([clang / host_target().program_name], check=True)
    for folder in (clang, direct):
        subprocess.run(["node", "runtime/js/wasm-call.mjs", folder], check=True)
```

The example prints the same results four times. Each run includes
`4294967299 108` for two successful writes, `Write.Negative` for a failed
write, and `-2 -3 5` for an inner failure, an outer failure and a nested
success. After `Write.Full`, the three zeroes show the state left by both
clear operations.

## Selection and limits

- Supply the checked trait name and a nonempty tuple of distinct plain
  record names. Each record must implement the trait. Calls for other
  records remain static.
- Each dispatchable slot has a shared indirect caller. This includes inherited
  methods and instantiated defaults. The selected implementation receives
  one address for the duration of a checked shared or mutable loan.
  A [shared receiver produced by an expression](../../tests/fixtures/borrowed-dispatch-temporary.crk)
  is evaluated once and held until the call returns.
- The receiver must be a plain concrete record. Other arguments are
  by-value scalars. Results may be scalars or void, including nested typed
  error results. Methods requiring capabilities are unsupported.
- The source checker and ownership checks still apply. The mode introduces
  no stored trait objects, escaping loans or new source syntax.
- Check the diagnostics returned by `compile_path` before lowering. Ordinary
  lowering failures still raise `Fault`. Invalid Python argument types raise
  `TypeError` and unsupported selections raise `ValueError`.
