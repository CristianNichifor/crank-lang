# Reviewing Wasm SIMD prices

All rows in [candidate-prices.tsv](candidate-prices.tsv) are **pending review**.
The production [instruction profiler](../wasm_instruction_profile.py)
rejects each unpriced instruction, even in unreachable code. Only a
private profiler instance loads the proposed prices. The probe leaves
compiler defaults and production weights unchanged.

Run the complete inventory on Linux with Clang, LLD, llvm-objdump and Node.

```sh
python3 tools/profiling/simd_pricing_probe/run.py --include-narrow --require-complete
```

Re-run this command after changing emitted instructions, toolchains or
candidate prices. Without `--include-narrow`, the probe omits the separate
[Clang checksum experiment](../../../benchmarks/simd-checksum/README.md).
Without `--require-complete`, unseen candidates generate a warning.
An emitted opcode without a candidate always fails the probe.

## Decision table

Read `outputs/simd-pricing-probe/price-decisions.tsv` after a successful
run. Each row gives the opcode, mnemonic, class, production status,
decision, proposed price, derivation and the builds that emitted it.
A unit is the cost of one ordinary guest instruction. The proposals
use one unit per ordinary vector operation. For division they retain
the scalar charge per lane, giving four times six units for `f32x4.div`
and two times eight units for `f64x2.div`. Hardware latency and throughput
require separate measurements.

Each `*_delta_plus_one` column gives the increase in weighted units when
only that row's price rises by one. It equals the execution count for
that workload. For any proposed price change, multiply this column by
the difference between the new and current candidate prices.
`loop_delta_if_unit` shows the effect of replacing that candidate
with a unit price in the 257-round synthetic loop.

| Workload | Evidence |
| --- | --- |
| Candidate loop | Executes every row once per round, except for 60 vector constants supplying operands. It contributes no compiler sightings. |
| Direct matrix | Calls each Crank operation in the matrix 17 times. Each emitted SIMD instruction must execute once per round. |
| Clang ambient | Measures ordinary C loops in the SIMD-enabled release build. It divides 65 single-precision and 33 double-precision values. The probe reconciles vector division charges with the remaining scalar divisions. |
| Hosted Direct checksum | Runs the unmodified experimental Crank build for 257 rounds. Both Wasm backends also run the scalar workload. |
| Narrow Clang experiment | Uses generated C with the vector guard changed for this experiment. This is separate from the hosted Clang build. |

## Independent checks

The probe puts each opcode alone in an unreachable function and checks
engine validation alongside the precise production rejection. It tests
truncated encodings, illegal alignments, shuffle indices and lane numbers.
LLVM disassembly verifies instruction boundaries and mnemonics on the
synthetic loop and each compiler artifact. This covers candidate names
even when the current compiler omits them.

`candidate-counts.json` contains raw and weighted costs for individual
runs, including zero and repeated calls. For attributed runs, a second
replay prices all candidates at two units and checks the sum of their
contributions against the whole workload. `observations.json` records
the static inventories. `coverage.json` records which compiler builds
saw each row, plus any unobserved candidates. Check `tool-versions.txt`
before comparing different runs.
