# Byte regex split with a field limit

Compile `=` once. Each round splits a key and value into at most two
fields, preserving any later equals sign. Add one per field plus the sum of
the byte values. The inputs `a=b=c` and `x==` contribute 357 and 183.
Sixteen rounds print 4320. Round counts must fit in a u32.

```sh
./crank test benchmarks/regex-split-limit/main.crk --backend all
python3 tools/profiling/wasm_instruction_profile.py benchmarks/regex-split-limit/main.crk --function verify --rounds 0 64 --engine direct
```
