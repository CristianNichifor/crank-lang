# Byte regex cursor

Each round scans one input to exhaustion using a single compiled pattern.
Each match contributes one plus its start and end byte offsets. The first
input `12xx3` contributes 31, including an empty match at the end. The
second input `a7` contributes 10, including empty matches at both ends.
Sixteen rounds print 328. Round counts must fit in a u32.

Run the fixture and measure the guest instructions per round from the root.

```sh
./crank test benchmarks/regex-cursor/main.crk --backend all
python3 tools/profiling/wasm_instruction_profile.py benchmarks/regex-cursor/main.crk --function verify --rounds 0 64 --engine direct
```
