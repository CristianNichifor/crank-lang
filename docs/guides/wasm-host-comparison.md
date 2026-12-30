# Compare Direct and Clang Wasm on x64 and ARM64

The [Wasm application evidence workflow](../../.github/workflows/wasm-application-evidence.yml)
runs on x64 by default. When the CI slot is clear, request both architectures
on the same revision.

```sh
gh workflow run wasm-application-evidence.yml --ref dev -f include_arm64=true
```

Find the resulting run ID in Actions. Download both artifacts into a fresh
directory. Replace `RUN_ID` and `ATTEMPT` below with the numeric run ID and
attempt number. The first attempt is 1.

```sh
gh run download RUN_ID --pattern 'wasm-application-*' --dir wasm-results
python3 -m tools.bench.compare_wasm_hosts \
  wasm-results/wasm-application-RUN_ID-ATTEMPT \
  wasm-results/wasm-application-RUN_ID-ATTEMPT-arm64
```

The command only reads `host.txt` and `profiles.json`. With one directory it
reports which architecture is missing. For two directories it requires
distinct architectures and the same revision, Node version, Node flags,
inputs, expected results and module hashes for the three displayed workloads.
A module mismatch means the two machines ran different binaries. Check
the compiler versions in each `host.txt` before comparing timings.

## Reading the results

Each row covers one large input on one host. Direct and Clang times are
medians in milliseconds. The ratio column takes the median of four
within-round Direct / Clang guest time ratios. A value of 1.20 means Direct
took 20% longer by that measure. Dividing the two median times can give
a different value.

The two order columns each cover two rounds. If the faster engine changes
with order, repeat the run before attributing the difference to code
generation. The last column counts strict Direct wins across all four
pairs. Keep each host separate and check small inputs and module sizes
before accepting an optimization. These samples cover the candidate
engines only. For changes against the PR base, see the separate instruction
counts in the [workflow summary](ci.md#wasm-application-evidence).
