# JSON object lookup

The exported `verify(rounds)` takes a round count in the u32 range. Even
indices look up an escaped key followed by a duplicate and add the length
of the first matching value. Odd indices search the full object for a
missing key and add one. The checksum is four per pair plus three for an
unpaired round. The default program prints 32.

Run correctness checks and collect guest instruction counts from the root.

```sh
./crank test benchmarks/json-lookup/main.crk --backend all
python3 tools/profiling/wasm_instruction_profile.py benchmarks/json-lookup/main.crk --function verify --rounds 0 64 --engine direct
```
