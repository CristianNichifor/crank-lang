# Experimental Direct Wasm immediate try-push fusion

Fusion is **off by default**. Paired runtime measurements found workload-dependent
results, including a warmed medium-input regression despite the reduced fill
counts below. It remains available for explicit experiments:

```sh
python uni.py build examples/config-arena-report.uni --target wasm --wasm-backend direct --wasm-fuse-try-push -o outputs/try-push-experiment
```

The Python constructor and build API accept `fuse_try_push=True`; their default
is `False`. The CLI flag is rejected for native, mixed-target and Clang Wasm
builds before output mutation. Normal Direct builds retain the baseline lowering.

When enabled, the Direct emitter specializes exactly `try buffer_push(mut buffer, item)` when
the call returns `!void` and the enclosing function returns an error union.
It shares the existing push implementation; no general error-union or zeroing
rule changes.

The destination is captured first, then the item is evaluated once, then the
current length/capacity is tested. Success writes the element, clears a moved
source and increments length as before. Because the surrounding `try` consumes
the status immediately, success needs no local `!void` record, zero fill or
subsequent tag test.

On full capacity, the offered owner is destroyed and cleared once. The complete
caller return aggregate is zeroed, its failure/error fields are initialized,
and the existing unwind, defers and stack epilogue run before return. This
preserves initialized inactive payload/padding and ordinary error cleanup.
Fallible item evaluation still propagates before the push itself. Owning-result
calls, saved results, explicit catch/comparison uses and ordinary helper calls
retain their existing paths. Runtime traps retain their immediate-abort behavior.

## Counter evidence

The baseline is `638735c`. Scratch probes reconstructed verified original Wasm
instruction bytes and counted calls, `memory.copy` and `memory.fill` without
collecting clocks. Each invocation checked exact status, full input consumption
and stdout against the independent arena-parser oracle. The table records the
fourth invocation on one instance after three checked warmups, using the
23,339-byte medium workload:

| Dynamic operation | Baseline | Candidate |
| --- | ---: | ---: |
| memory.fill operations | 76,093 | 43,002 |
| memory.fill bytes | 2,360,697 | 1,301,785 |
| memory.copy operations | 35,306 | 35,306 |
| memory.copy bytes | 934,136 | 934,136 |

The difference is exactly 33,091 eligible pushes times the 32-byte `!void`
record. There was no whole-result copy to remove on this immediate-call path:
`capture()` already captures the result pointer. The optimization removes its
success initialization and bypasses equivalent intermediate failure records.

Selected unrounded function-frame reservations change as follows:

| Function | Bytes before → after |
| --- | ---: |
| copy_name | 344 → 248 |
| decode_value | 440 → 248 |
| composite | 552 → 264 |
| append_in | 824 → 744 |
| rehash_in | 984 → 904 |

The complete emitted arena fixture changes from 57,422 to 56,377 bytes. These
counts establish less generated work for this input, not a runtime speedup or a
general cost model. Instrumentation changes execution characteristics; the paired runtime findings are mixed rather than a general speedup.

Focused tests cover owning success/full failure, destruction before deferred
observation, LIFO defers, nested owning return targets, fallible items,
exactly-once operand order, nonimmediate fallback and fixed-region reuse across
interpreter/native/Clang-Wasm/Direct-Wasm execution.

A native ASan/UBSan/LSan control also passed three repeated owning-full-failure
and deferred-cleanup calls. It validates the C semantic oracle used by the
differential tests; it does not instrument the changed Direct Wasm branch.
