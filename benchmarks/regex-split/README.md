# Byte regex split

Compile `,|,,` once. Each round creates a split iterator and sums one per
field plus the values of its bytes. The two inputs `a,,b,` and `,x,,` each
yield three fields and contribute 198 and 123 respectively. Sixteen rounds
print 2568. Round counts must fit in a u32.

```sh
./crank test benchmarks/regex-split/main.crk --backend all
python3 tools/profiling/wasm_instruction_profile.py benchmarks/regex-split/main.crk --function verify --rounds 0 64 --engine direct
```
