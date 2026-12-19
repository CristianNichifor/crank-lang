# Byte regex literal replacement

Compile `a*` once, then replace each match with a hyphen in a four-byte
buffer. Rounds alternate between `baa` yielding `-b--` (233) and `aa`
yielding `--` (90). The sums include the replacement for the empty match
at the final boundary. Sixteen rounds print 2584. Round counts must fit
in a u32.

```sh
./crank test benchmarks/regex-replace/main.crk --backend all
python3 tools/profiling/wasm_instruction_profile.py benchmarks/regex-replace/main.crk --function verify --rounds 0 64 --engine direct
```
