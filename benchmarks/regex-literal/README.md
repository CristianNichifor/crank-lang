# Byte regex literal escaping

Each round escapes one byte string and sums the resulting byte values.
The inputs alternate between `a|b` (411) and `x.+` (393). Sixteen rounds
print 6432. Round counts must fit in a u32.

```sh
./crank test benchmarks/regex-literal/main.crk --backend all
python3 tools/profiling/wasm_instruction_profile.py benchmarks/regex-literal/main.crk --function verify --rounds 0 64 --engine direct
```
