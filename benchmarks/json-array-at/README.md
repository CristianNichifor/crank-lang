# JSON array lookup

The exported `verify(rounds)` takes a round count in the u32 range and
cycles through the three immediate elements of an array followed by one
out-of-range lookup. Add the source lengths 4, 5 and 3 for the elements
and 1 for the missing index. Each group of four rounds contributes 13.
The default program prints 52.

Run correctness checks and collect guest instruction counts from the root.

```sh
./crank test benchmarks/json-array-at/main.crk --backend all
python3 tools/profiling/wasm_instruction_profile.py benchmarks/json-array-at/main.crk --function verify --rounds 0 64 --engine direct
```
