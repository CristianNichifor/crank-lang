# Direct Wasm budgets

`budgets.json` holds absolute baselines for the Direct Wasm release module of
existing benchmark fixtures. `tools/bench/wasm_budgets.py` checks them:

```sh
python3 tools/bench/wasm_budgets.py check                 # exit 0 within, 1 over, 2 no valid comparison
python3 tools/bench/wasm_budgets.py check --only 'json/*' --verbose
```

- `static` metrics describe the module's bytes. Nothing is executed.
- `dynamic` metrics count the work of one run of `main` with fixed input.
  They are exact instruction counts, not times.
- `--timings` prints wall-clock times. They are never compared or recorded.

`max_increase_percent` lists the gated metrics: `module_bytes`, `code_bytes`
and `cost` may each rise 1% above the baseline. The other counts are recorded
to explain a failure. `bench_changed.py --max-count-increase` compares two
revisions; these baselines stay put, so small rises cannot add up unseen.

## Changing a baseline

A justified change records new baselines in the same pull request:

```sh
python3 tools/bench/wasm_budgets.py record --only 'json/*'
```

It prints each gated change, and the diff of `budgets.json` shows the rest.
Record improvements too: `check --ratchet` fails when a gated metric is better
than its baseline by more than its percentage. A changed counting model
(`wasm_instruction_profile` prices) needs a full `record`; a changed fixture
input needs a `record` of that fixture.

To add a workload, add an entry with `"program": "NAME/CASE"` (a case of
`benchmark_programs.GENERATORS`) or `"main": "LABEL"` (a row of
`bench_changed.MAIN_WORKLOADS`), an `input_sha256` of `""` and 0 for every
metric, then run `record --only ID`.

## Composing the steps

Measuring and comparing can run separately, for example to keep the
measurement as a CI artifact:

```sh
python3 tools/bench/wasm_budgets.py measure --timings -o outputs/wasm-now.json
python3 tools/bench/wasm_budgets.py check --measured outputs/wasm-now.json --json
```

It needs Python, Node.js and this checkout, and no other tool. The Clang Wasm
backend is not budgeted: its bytes depend on the installed LLVM version.
