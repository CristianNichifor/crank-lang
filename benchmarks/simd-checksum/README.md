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
