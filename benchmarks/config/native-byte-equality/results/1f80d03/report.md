# Native byte-slice equality benchmark

Compared baseline `b9e3fad993db4d3884fa9ae99bd6f265b5af8014` with candidate `1f80d0389f9750af8b5af14879afbd89f2339629` on the same unique 2,048-entry configuration input. 9 paired rounds used shuffled fresh-process runs.

| Metric | Baseline ms | Candidate ms | Paired reduction ms | Paired speed ratio | C control ms |
| --- | ---: | ---: | ---: | ---: | ---: |
| Process wall | 17.731 [16.074–19.203] | 10.247 [8.914–11.445] | 7.651 [6.611–9.002] | 1.744 [1.578–1.956] | 9.991 [8.903–12.054] |
| Duplicate scan | 12.149 [11.000–13.102] | 6.700 [5.944–7.963] | 5.571 [4.186–6.513] | 1.802 [1.526–2.028] | 6.800 [5.964–7.529] |

| Other phases | Baseline ms | Candidate ms | C control ms |
| --- | ---: | ---: | ---: |
| Input | 0.220 [0.187–0.317] | 0.210 [0.191–0.302] | 0.212 [0.185–0.468] |
| UTF-8 | 0.147 [0.122–0.166] | 0.198 [0.159–0.206] | 0.104 [0.087–0.123] |
| Field construction | 0.547 [0.479–0.587] | 0.477 [0.419–0.605] | 0.308 [0.265–0.341] |
| Table growth | 0.025 [0.022–0.039] | 0.025 [0.022–0.091] | 0.033 [0.029–0.072] |

Cells show medians and observed min–max. Paired reductions are baseline minus candidate within each round. Paired ratios divide baseline by candidate within each round.

Process wall includes startup, input, output and cleanup using uninstrumented executables. Phase times come from separate builds with coarse monotonic clocks and inclusive callees. The phase scopes leave some work unmeasured, and instrumentation can change optimization.

All 1,320 native oracle comparisons passed. Both revisions gave the expected result and consumed the complete input on each Wasm backend. Direct Wasm bytes matched exactly, and Clang Wasm standard sections matched. Wasm controls were untimed.

The C reference was held fixed as a same-session control. Results are local to this workload and toolchain. The run used warm, unmanaged caches in a project-only quiet window.

Exact commands, tool identities, source and binary hashes, and all samples are in `raw.json`.
