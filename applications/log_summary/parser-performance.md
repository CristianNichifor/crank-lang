# Log summary parser performance

On the standard 20,000-line medium log-summary workload, checking the
fixed-width timestamp in place and validating service bytes while finding
the field end reduced native instructions by 22.7% in isolation. The timestamp check
still validates shape alone. Level and duration use the existing parsers,
and the summary and diagnostics match the oracle byte for byte.

| Release metric | Before | Parser alone | Parser with shared reader | Combined change |
| --- | ---: | ---: | ---: | ---: |
| Native Callgrind instructions | 14,555,699 | 11,254,536 | 11,294,590 | −22.4% |
| Direct Wasm fuel | 71,339,287 | 47,420,662 | 47,540,698 | −33.4% |
| Clang Wasm fuel | 50,324,774 | 32,113,438 | 32,113,438 | −36.2% |
| Direct Wasm module bytes | 39,472 | 39,652 | 39,898 | +1.08% |
| Clang Wasm module bytes | 95,798 | 96,187 | 96,413 | +0.64% |

The baseline was commit `3310b76c9`. All three versions used the release
commands from `tools/bench/benchmark_programs.py` with Clang 22 for native
and Clang Wasm. Each run read the `medium` case from `log_summary()` on
stdin. The fixture is 1,194,063 bytes with SHA-256
`6ab66fdd4daaef5a90a088cd4c69e7a6ca90a3f3eb7ae24a99361b49843ca023`.

Native totals are Valgrind 3.22.0 Callgrind `Ir`. Callgrind attributed
8,993,475 instructions to the largest source-file entry within the
inlined `add_line` path at baseline and 5,747,136 after the change. Wasm
totals are the change in fuel across `uni_run` in Wasmtime 51.0.0, with
host callbacks supplying stdin bytes, reporting no arguments and
capturing stdout. The Wasm runs consumed the full input, exited with
status zero and produced the oracle's output.

The checked-in Direct Wasm budget also passed with
`python3 tools/bench/wasm_budgets.py check --only 'log-summary/*'`.
