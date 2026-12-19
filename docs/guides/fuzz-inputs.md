# Compare binary inputs across four backends

The developer tool `tools/checks/fuzz_differential.py` runs a trusted Crank
program with the same stdin on the interpreter, native, Clang Wasm and Direct
Wasm. It checks stdout byte for byte and compares exit codes or traps.
An identical trap on all four backends counts as agreement. Stderr, trap
messages and signals are outside the comparison.

Run from the repository root with Python, Clang, wasm-ld and Node available.
Use a trusted project with a `main` function. Replay checks imports and
permissions using the original project and refuses reachable host effects
beyond standard streams. Compilation and execution use a temporary build
directory. This tool runs native code and provides no security sandbox.

## Run a campaign

For example, use the repository's stream-reading fixture and a small seed
file in a fresh directory.

```sh
work=$(mktemp -d)
printf 'abc' > "$work/seed.bin"
python3 tools/checks/fuzz_differential.py \
  --replay tests/fixtures/host-stream-read.crk --input "$work/seed.bin" \
  --mutations 16 --mutation-seed 9 > "$work/report.json"
```

The baseline is case 0. Each later case edits the original input independently
by flipping a bit, deleting or inserting bytes, or replacing a span with a
boundary byte. An empty baseline gets new bytes. The seed defaults to zero
and fits an unsigned 64-bit integer. The input and each mutation are limited
to 65,536 bytes. Omitting `--input` starts with empty stdin.

A campaign tries at most 100 mutations after the baseline. It builds once and
starts fresh interpreter, native and Wasm executions for each input. A complete
run above reports 17 agreements. Use `--release` for optimized Clang builds.

## Replay a finding

The first divergence, execution error or inconclusive case ends the campaign
with exit status 1. Its JSON report includes `case` and the exact binary input
as `input_base64`. A divergence also includes backend groups, statuses and
base64 stdout. Setup errors, such as a permission refusal, have no input case.

If the report contains a failing case, extract it and replay without mutations.
Use the same project, compiler and release setting.

```sh
python3 - "$work/report.json" "$work/failed.bin" <<'PY'
import base64, json, pathlib, sys
report = json.loads(pathlib.Path(sys.argv[1]).read_text())
data = base64.b64decode(report["input_base64"], validate=True)
with open(sys.argv[2], "xb") as file:
    file.write(data)
PY
python3 tools/checks/fuzz_differential.py \
  --replay tests/fixtures/host-stream-read.crk --input "$work/failed.bin"
```

For generated Crank programs, see [the compiler guide](compiler-guide.md).
