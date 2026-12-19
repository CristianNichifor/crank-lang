# Numeric addresses and endpoints

Each round of `verify` parses one bracketed IPv6 endpoint, writes its canonical spelling
into a fixed buffer and sums the resulting ASCII bytes. The two inputs
alternate. The first produces `[2001:db8::1:0:0:1]:443` (1,388), the second
`[::ffff:192.0.2.1]:65535` (1,529). Sixteen rounds print 23336.
Use a round count that fits in a u32.

`verify_mixed` alternates between an IPv4 endpoint and a mapped IPv6
endpoint. It checks equality after a wire round trip and sums each
canonical spelling. The outputs `192.0.2.1:443` and `[::ffff:192.0.2.1]:443`
contribute 654 and 1,420 respectively. Sixteen rounds return 16,592.

`verify_address` parses a bare address, formats it and attaches port 443.
It sums the canonical address text and the encoded endpoint bytes.
`192.0.2.1` contributes 824 and `::ffff:192.0.2.1` contributes 1,916.
Sixteen rounds return 21,920.

`verify_prefix` parses alternating IPv4 /25 and IPv6 /65 networks with
host bits set. Each round tests one member and one nonmember and adds
the network length in bits. Sixteen rounds return 720.

`verify_prefix_text` parses the same networks and sums the bytes of their
canonical spellings. `192.0.2.128/25` contributes 697 and
`2001:db8:0:0:8000::/65` contributes 1,247. Sixteen rounds return 15,552.

```sh
./crank test benchmarks/net-address/main.crk --backend all
python3 tools/profiling/wasm_instruction_profile.py benchmarks/net-address/main.crk --function verify --rounds 0 64 --engine direct
python3 tools/profiling/wasm_instruction_profile.py benchmarks/net-address/main.crk --function verify_mixed --rounds 0 64 --engine direct
python3 tools/profiling/wasm_instruction_profile.py benchmarks/net-address/main.crk --function verify_address --rounds 0 64 --engine direct
python3 tools/profiling/wasm_instruction_profile.py benchmarks/net-address/main.crk --function verify_prefix --rounds 0 64 --engine direct
python3 tools/profiling/wasm_instruction_profile.py benchmarks/net-address/main.crk --function verify_prefix_text --rounds 0 64 --engine direct
```
