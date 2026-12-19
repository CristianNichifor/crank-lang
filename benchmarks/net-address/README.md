# Numeric endpoint formatting

Each round parses one bracketed IPv6 endpoint, writes its canonical spelling
into a fixed buffer and sums the resulting ASCII bytes. The two inputs
alternate. The first produces `[2001:db8::1:0:0:1]:443` (1,388), the second
`[::ffff:192.0.2.1]:65535` (1,529). Sixteen rounds print 23336.
Use a round count that fits in a u32.

```sh
./crank test benchmarks/net-address/main.crk --backend all
python3 tools/profiling/wasm_instruction_profile.py benchmarks/net-address/main.crk --function verify --rounds 0 64 --engine direct
```
