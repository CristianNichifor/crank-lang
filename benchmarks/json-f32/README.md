# JSON binary32 conversion

The exported `verify(rounds)` accepts a u32 round count. It alternates
between the exact midpoint above 1 and a decimal just above that midpoint.
The first rounds to 1 (bits 1065353216), and the second rounds to its
successor (bits 1065353217). Each pair contributes 2130706433. Converting
through binary64 would round both to the midpoint and lose one per pair.

Run the four-backend checks and measure guest instructions from the root.

```sh
./crank test benchmarks/json-f32/main.crk --backend all
python3 tools/profiling/wasm_instruction_profile.py benchmarks/json-f32/main.crk --function verify --rounds 0 64 --engine direct
```
