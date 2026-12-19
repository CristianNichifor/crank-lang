# Explicit SIMD checksum

`checksum(seed, rounds)` adds the lane increments 1, 3, 7 and 2147483649 to a
four-lane `u32` vector, once per round, with modulo-2³² arithmetic. The scalar
result is the weighted sum of the four final lanes using weights 1, 3, 5 and 7.
Both inputs arrive through the exported scalar signature. The independent
oracle uses the closed-form scalar expression for each lane.

Run the six correctness cases through all four backends from the repository
root.

```sh
./crank test benchmarks/simd-checksum/main.crk --backend all
python3 benchmarks/simd-checksum/oracle.py 2147483648 1024
```

The default main prints the checksum for this same seed and round count,
34359791616. For the instruction profiler, the single-argument
`verify(rounds)` export fixes the seed at 2147483648 and accepts round counts
from 0 to 4294967295.

```sh
python3 tools/profiling/wasm_instruction_profile.py benchmarks/simd-checksum/main.crk --function verify --rounds 0 1024 --engine direct
```

`oracle.json` records the input pairs, final lanes and checksums from the six
correctness cases. Arbitrary valid inputs can be checked with the oracle
script. To exercise the runtime-input export on Wasm, build and call the
export by name.

```sh
./crank build benchmarks/simd-checksum/main.crk --target wasm --wasm-backend direct --release -o outputs/simd-checksum/direct
node runtime/js/wasm-call.mjs outputs/simd-checksum/direct checksum 4294967292 65
python3 benchmarks/simd-checksum/oracle.py 4294967292 65
```

The guest instruction profiler requires explicit prices for emitted
instructions. SIMD-enabled builds remain subject to that requirement.

## Narrow vector code generation

`narrow.crk` exercises the experimental native 16-bit add. Eight lanes start
at a runtime seed and advance by distinct increments each round, wrapping
modulo 65536. The checksum weights the lanes from one to eight. The
independent oracle uses multiplication instead of a loop.

Run from the repository root on Linux with Clang, LLD, LLVM objdump and Node.

```sh
./crank fmt --check benchmarks/simd-checksum/narrow.crk
./crank test benchmarks/simd-checksum/narrow.crk --backend all
python3 benchmarks/simd-checksum/check_narrow.py
python3 tools/profiling/wasm_instruction_profile.py benchmarks/simd-checksum/narrow.crk --function verify --rounds 0 1024 --engine direct
```

The test block runs six cases on all four backends. The Python probe then
checks 54 runtime inputs per build, including wraparound and loop tails,
on native, Clang Wasm and Direct Wasm with vector emission off and on.
It checks the exported native function for `paddw` on x86-64 and `add`
on eight halfwords on arm64. Only the host executes native code. Both
vector Wasm builds must contain `i16x8.add`. The probe compares the
profiler decoder against LLVM disassembly and requires production
rejection of unpriced instructions. The loop can be simplified by an
optimizer, so instruction counts alone cannot establish throughput.

The Clang Wasm vector experiment changes one guard in a temporary copy
of emitted C to select the native vector addition under `-msimd128`.
Regular Clang Wasm builds keep their scalar path. The probe leaves all
weights unchanged and lists missing candidates in
`outputs/simd-checksum/narrow/report.json`. With Clang 22.1.8 this
experiment emitted six operations beyond the initial 43 candidates:
`v128.const`, `i8x16.shuffle`, `i32x4.extend_low_i16x8_u`, `i32x4.mul`,
`i64x2.extend_low_i32x4_u` and `i64x2.mul`.
