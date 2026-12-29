# Compare binary inputs across four backends

`crank fuzz --replay` runs a trusted Crank
program with the same stdin on the interpreter, native, Clang Wasm and Direct
Wasm. It checks stdout byte for byte and compares exit codes or traps.
If all backends trap with identical stdout, the run counts as agreement.
Trap locations help verify and shrink a disagreement once found.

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
./crank fuzz \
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
`--steps` sets the interpreter's execution budget for each case and each
reduction trial. It defaults to 200,000 steps. Reaching the limit yields an
inconclusive result. Generated programs also get a fresh interpreter
budget for every seed and reduction attempt. This budget does not bound
compilation or execution of the compiled programs.

## Replay a finding

The first divergence, execution error or inconclusive case ends the campaign
with exit status 1. The JSON report records the case index and exact binary
input in `case` and `input_base64`. A divergence also includes backend groups,
statuses and base64 stdout. Setup errors such as a permission refusal occur
before any input case.

The `replay` field contains a shell command that reruns the original invocation
with absolute paths and the same settings. Rerunning a campaign regenerates its
inputs from the original seed file and mutation seed.

Replay a divergence or interpreter step-limit finding directly from a saved
JSON report of up to 2 MiB.
Supply the trusted program explicitly. The tool ignores the program path
in the report and checks the current project's permissions again.

```sh
./crank fuzz \
  --replay tests/fixtures/host-stream-read.crk --case "$work/report.json"
```

The tool restores the exact stdin bytes, interpreter step budget and debug or
release mode. It runs one case without regenerating mutations. For a divergence,
the new report sets `reproduced` when the same backends disagree with the same exit codes or
trap statuses, stdout agreement groups and any recorded `trap_site` values.
`exact_match` also requires identical stdout for each backend.
The command exits 0 if all four backends now agree and 1 if any divergence
remains, even if it differs from the original finding.

For a larger report, an execution error or an inconclusive case without a
recorded `step_limit_site`, extract the input manually. Use the same project,
compiler release mode and interpreter step budget.

```sh
python3 - "$work/report.json" "$work/failed.bin" <<'PY'
import base64, json, pathlib, sys
report = json.loads(pathlib.Path(sys.argv[1]).read_text())
data = base64.b64decode(report["input_base64"], validate=True)
with open(sys.argv[2], "xb") as file:
    file.write(data)
PY
./crank fuzz \
  --replay tests/fixtures/host-stream-read.crk --input "$work/failed.bin"
```

## Reduce a divergent input

A campaign with a positive `--mutations` count automatically shrinks the
first disagreement on a nonempty input, including the baseline. Each backend
must return an exit code from 0 to 255 or trap at an identifiable site.
Signals and traps without a location, including native release traps, skip
automatic reduction. Add `--no-minimize` to skip the extra runs.
The replay command preserves that choice. Single inputs and saved cases
only run reduction when you request it.

Use `--minimize` to reduce a single replay or to include other divergences
and interpreter step limits in a campaign. The tool reruns the original
case, tries up to 32 byte-range deletions and verifies any shorter result.
Use `--trials N` with `--minimize` to choose a limit between 1 and 32.
Generated programs use the same limit for line or block deletions.
If no half-sized deletion of the original binary input works, the reducer
also tries deleting the middle while keeping 1, 2, 4 or 8 bytes at each
end. These attempts count toward the same limit. This helps isolate an
output difference that needs both a header and a terminator.
The original and final verification runs are separate from that limit.
It reuses the same build. Each accepted deletion preserves which backends
agree on stdout, each exit code or trap status and each recorded trap site.
The site identifies a source location and runtime error code. When those
are unavailable, Wasm can use the engine's instruction frames and trap
reason. Those offsets may change after a rebuild. Output bytes may change.
The original seed file stays untouched.

The JSON report retains the original results and `input_base64`. It adds
`minimized_input_base64`, `minimized_input_bytes` and `reduction_trials`.
To replay the reduced case, add `--reduced` to the `--case` command.
This checks groups, statuses and recorded sites and omits `exact_match` because
stdout may change during reduction. For manual extraction use
`minimized_input_base64` and choose a fresh output file. An empty string represents
zero bytes. The reduced input can equal the original if no deletion worked.
If the disagreement changes during verification or execution fails, the
report includes `reduction_error` and keeps the original finding. A
divergence still exits with status 1.

## Reduce an interpreter step-limit finding

A large input can exhaust the interpreter budget before a single compiled
backend runs. With `--minimize`, replay tries to isolate a smaller input
that hits R001 at the same file, line and column with the same step count.
It checks each deletion with a fresh interpreter. The trial and verification
limits are the same as for a divergence.

```sh
work=$(mktemp -d)
python3 -c 'import sys; sys.stdout.buffer.write(bytes(1024))' > "$work/seed.bin"
./crank fuzz --replay tests/fixtures/host-stream-read.crk --steps 500 \
  --input "$work/seed.bin" --minimize > "$work/limit.json"
./crank fuzz --replay tests/fixtures/host-stream-read.crk \
  --case "$work/limit.json" --reduced
```

Both commands exit 1 if the budget runs out. The outcome remains
`inconclusive`. A saved case restores the step budget and reports
`reproduced` when `step_limit_site` matches, including the recorded path.
Moving the project can change this comparison. No stdout comparison
is available for an interrupted interpreter. A repeated limit alone
cannot establish a backend mismatch or an infinite loop.

For generated Crank programs, see [the compiler guide](compiler-guide.md).
