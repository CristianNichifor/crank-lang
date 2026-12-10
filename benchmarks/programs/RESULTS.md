# Local program benchmarks, 4 December 2026

On the large inputs, Unified native release evaluated 32,768 expressions in 4.035 ms and validated 8,192 packets in 5.457 ms, including process startup and stdin/stdout. Direct Wasm produced smaller modules and had shorter full build times for both workloads. The Clang Wasm modules spent less time executing both large inputs under the same Node adapter.

Intel Core i9-9980HK, x86-64 Linux 7.2.4-arch1-2, glibc 2.44. Python 3.14.0, Clang 22.1.8, rustc 1.99.0, Go 1.27.4, Zig 0.17.1 and Node 25.1.0. Measurements ran from 09:29:18 to 09:32:20 UTC. The project suspended other builds and tests. The shared machine remained available for other user workloads. Five sequential samples per cell give a local median sensitive to scheduling, CPU frequency and cache state.

All 208 compiled and 20 interpreter comparisons matched expected stdout and exit status, including malformed inputs. All 210 timed runs also matched. On the large inputs, the expression sum was −39,712,943 and the packet digest was 5,374 over 1,084,120 wire bytes. The archive includes every timing sample, exact oracle outputs, build commands, tool versions and SHA-256 hashes for data, sources and artifacts. Dataset seed was 173205. [Raw measurement record](results/local-2026-12-04.json) · [Methodology and reproduction](README.md)

## Native programs

Median milliseconds from launching the executable through exit, including piped input and captured stdout. Each port uses its own stdin buffering and allocator. For example, the expression C port reads into a fixed buffer while Unified grows its input buffer. Small inputs are sensitive to launch overhead.

| Workload / size | Input bytes | Unified release | C | Rust | Go | Zig |
| --- | --- | --- | --- | --- | --- | --- |
| Expressions / small | 559 | 1.331 | 0.588 | 0.856 | 1.460 | 0.758 |
| Expressions / medium | 36,160 | 0.897 | 0.648 | 1.089 | 1.729 | 0.886 |
| Expressions / large | 577,947 | 4.035 | 2.986 | 3.389 | 4.736 | 3.934 |
| Packets / small | 1,510 | 0.731 | 0.769 | 0.958 | 1.439 | 0.576 |
| Packets / medium | 68,363 | 1.161 | 1.085 | 1.235 | 1.995 | 0.968 |
| Packets / large | 1,084,120 | 5.457 | 4.847 | 5.739 | 6.870 | 5.167 |

## Wasm execution

Median milliseconds, fresh Node process and instance per run, same production adapter. Guest time includes synchronous host callbacks and copies. Wall time includes launching Node, returning the measurement and exiting. Each column has its own median. Node used eager module compilation and could tier during execution.

| Workload / size | Wasm | Node to entry | Adapter + reads | Module compile | Instantiate | Guest | Process wall |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Expressions / medium | Clang | 26.053 | 10.526 | 0.316 | 0.222 | 0.754 | 46.784 |
| Expressions / medium | Direct | 28.156 | 10.935 | 3.647 | 0.284 | 4.485 | 57.888 |
| Expressions / large | Clang | 28.938 | 12.426 | 0.350 | 0.251 | 5.709 | 56.509 |
| Expressions / large | Direct | 27.428 | 11.585 | 3.737 | 0.302 | 19.311 | 71.017 |
| Packets / medium | Clang | 28.491 | 10.514 | 0.262 | 0.210 | 1.078 | 48.390 |
| Packets / medium | Direct | 29.519 | 11.406 | 3.560 | 0.259 | 2.357 | 56.456 |
| Packets / large | Clang | 28.751 | 11.481 | 0.248 | 0.204 | 12.801 | 63.435 |
| Packets / large | Direct | 27.996 | 11.621 | 0.352 | 0.211 | 21.840 | 75.102 |

## Compiler measurements and sizes

Median milliseconds. Each in-process measurement has its own starting point. The artifact API includes emission and file writes. Full commands include tool startup and normal outputs. The Unified native command also produces a shared library. Validation had already populated the filesystem cache, and Go and Zig could reuse persistent build caches. These command times describe the recorded cache conditions.

| Compiler operation | Expressions (ms) | Packets (ms) |
| --- | --- | --- |
| Source through typed IR | 14.741 | 5.644 |
| Typed IR to direct binary and manifest in memory | 8.055 | 3.768 |
| Typed IR to direct artifacts on disk | 11.234 | 6.270 |

Executable and module sizes are as built. Debug information, runtime linkage and the set of outputs differ by toolchain. C and Unified native release used Clang optimization level 2 with debug information. Rust used optimization level 2 with overflow checks enabled, Go used its optimizing compiler, and Zig used ReleaseSafe with libc linked for expressions.

| Full compiler command | Expressions (ms) | Packets (ms) | Expression artifact (bytes) | Packet artifact (bytes) |
| --- | --- | --- | --- | --- |
| Unified native release | 534.392 | 486.050 | 38,024 | 33,648 |
| Unified Clang Wasm release | 354.799 | 229.599 | 26,733 | 20,003 |
| Unified direct Wasm | 105.931 | 102.148 | 7,775 | 4,310 |
| C | 87.790 | 93.449 | 22,800 | 22,168 |
| Rust | 162.631 | 185.835 | 4,546,968 | 4,546,248 |
| Go | 37.989 | 41.875 | 2,370,829 | 2,370,227 |
| Zig | 15,587.348 | 17,545.898 | 3,512,680 | 3,995,440 |

## binary-trees over Slab/Id (handles slice 2, 2026-12-10)

`binary-trees/main_slab.uni` is the existing program with `Slab(Node)`,
`Id(Node)` and `enum Child { None, Some(Id(Node)) }` links; `main.uni` is
unchanged. Native release (`uni.py build --target native --release
--native-artifact exe`), input depth 17, user-space instructions from
`perf_event_open`, one run each, identical output on all four programs.

| Program | Instructions | vs C |
| --- | ---: | ---: |
| C `main.c`, `clang -O3` | 1,266,314,300 | 1.000 |
| `main.uni` (Buffer, usize links, checked) | 1,606,846,543 | 1.269 |
| `main_slab.uni`, brand proof disabled (checked) | 1,800,352,368 | 1.422 |
| `main_slab.uni`, brand proof (unchecked) | 1,725,684,767 | 1.363 |
| `main_slab.uni`, brand proof and niche `Child` (slice 7) | 1,495,771,646 | 1.181 |

The proof removes every index check in `build` and `check` (74.7M
instructions, 4.1%), but the slab program is still 7.4% above the buffer
program: a negative result against the design's prediction. The remainder
was not profiled; the candidates named in the design are the tagged `Child`
enum (a tag store per link, two tag tests and a payload trap test per
`match`) and the `slab_push` capacity test with its `!Id` result. The niche
layout for `enum { None, Some(Id(T)) }` (design slice 7) is the stated fix.

Slice 7 (same day, same command and input, identical output): the niche
layout makes `Child` one word and `Node` 8 bytes, and the slab program drops
to 1,495,771,646 instructions, 13.3% below the tagged layout and 6.9% below
the buffer program; it remains 18.1% above the C port.

The Slab + niche program is now the official `binary-trees/main.uni`
(`benchmark_programs.py` has no variants); the Buffer program it replaced is
recorded in the table above (1,606,846,543 instructions, 1.269x C) and stays in
git history.

## Sticky allocation: failed-state encoding (2026-12-10)

Slice 2 of docs/STICKY-ALLOC-DESIGN.md keeps the failed state of a `Buffer` in
the top bit of `capacity` instead of a header word: the header word of the
prototype grew every buffer by 8 bytes, the tag bit changes no layout.
Zero cost when unused, at 4cb18cc:

- Without `UNI_STICKY_VERIFY`:
  `python3 bench_changed.py --base origin/dev --candidate HEAD --samples 1 --exclude-suites config-arena --max-count-increase 1`
  exits 0 (`outputs/bench-changed/last.json`). The rows that differ from
  origin/dev are decreases that come with the merged slab-language branch
  (binary-trees medium: Direct Wasm cost 447,514,483 to 422,922,059, Clang
  Wasm 378,119,529 to 334,215,813); nbody and word-count are equal.
- With `UNI_STICKY_VERIFY=1` on a program with no push (nbody):
  `uni.py build benchmarks/programs/nbody/main.uni --release --target native --native-artifact exe`
  and `--target wasm --wasm-backend direct` emit byte-identical `module.c`
  and `module.wasm` with the flag at 0 and at 1 (sha256 compared by hand,
  not kept in a file). Clang Wasm compiles the same C.

Not measured: the executed cost of a program that uses the sticky forms.
Under the flag a plain store into a Buffer carries its own bound check and a
push compares signed; slice 3 measures both on binary-trees.
