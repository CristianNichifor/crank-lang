# Bounded byte replacement

This uses the same inputs and expected checksum as
[regex-replace](../regex-replace/README.md). Three match slots suffice for
every round, including empty matches at the end. The caller reuses the slots
across rounds. A separate log example keeps spaces inside the message intact.

```sh
./crank test benchmarks/regex-replace-limit/main.crk --backend all
python3 tools/profiling/wasm_instruction_profile.py benchmarks/regex-replace-limit/main.crk --function verify --rounds 0 64 --engine direct
```
