# JSON floating-point output

The exported `verify(rounds)` accepts a u32 round count. Even indices
serialize binary32 0.1 and odd indices serialize the smallest negative
normal binary64 by magnitude. Each pair adds the byte sums of `0.1` and
`-2.2250738585072014e-308` to the checksum.

Run correctness checks and collect guest instruction counts from the root.

```sh
./crank test benchmarks/json-write-float/main.crk --backend all
python3 tools/profiling/wasm_instruction_profile.py benchmarks/json-write-float/main.crk --function verify --rounds 0 64 --engine direct
```
