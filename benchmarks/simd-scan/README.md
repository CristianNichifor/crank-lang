# Visible ASCII prefix experiment

Each export in [main.crk](main.crk) takes a `u64` round count and returns
the sum of the visible prefix lengths as a `u64`. A visible byte lies
between `!` and `~`, inclusive. The first other byte ends the scan.

| Export | Implementation |
| --- | --- |
| `scan_word` | Current `bytes.visible_ascii_end` with eight-byte words |
| `scan_128` | 16 byte lanes and the first matching mask lane |
| `scan_256` | 32 byte lanes and the first matching mask lane |
| `scan_4x128` | Four 16-byte blocks combined into a 64-bit stop mask, then the 16-byte scan for any remainder |

The last row measures grouping existing 128-bit operations. It uses no
512-bit type. The vector widths describe source values. Emitted code
can use narrower operations or scalar instructions.

The scan starts one byte into a 68-byte array. Each round puts a space
at a different position in the remaining 67 bytes and restores the byte
after scanning. Round `i` has prefix length `(33 * i) % 67`, starting at
zero. One cycle visits every possible stop position and sums to 2,211.
The last three bytes exercise partial vectors. The short input measures
early exits and tails. Long-buffer throughput needs a separate experiment.

## Reproduce

From the repository root, run the focused tests and opt-in count check.
The profiler requires Node and uses the existing Direct Wasm compiler.

```sh
./crank fmt --check benchmarks/simd-scan/main.crk
./crank check benchmarks/simd-scan/main.crk
./crank test benchmarks/simd-scan/main.crk --backend interpreter
python3 benchmarks/simd-scan/check_counts.py
```

The [count check](check_counts.py) validates 0, 7, 67 and 134 rounds
for every export before reporting any comparisons. It subtracts the
67-round profile from the 134-round profile and divides by 67. Counts
include the moving stop, loop control and checksum work. A ratio below
one means fewer executed Wasm instructions than the word scan. Measure
elapsed time separately before changing the library implementation.
