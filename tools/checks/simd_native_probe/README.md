# Integer native SIMD code-generation probe

This opt-in experiment compares production scalar lowering with a private
Clang `vector_size(16)` implementation of `simd.wrapping_add` for all eight
fixed-width integer shapes. Both compile the same Crank fixture and retain the
same 16-byte aligned aggregate ABI. The experimental implementation uses
unsigned vector lanes and defined byte copying at the storage boundary.
It is local to the probe process.

From the repository root, with Clang and LLVM objdump on `PATH`:

```sh
python3 tools/checks/simd_native_probe/run.py
```

The command writes both emitted C sources, object files, disassemblies,
sanitized host executables and `report.json` below
`outputs/simd-native-probe`. It compiles at `-O2`, requires a width-correct
hardware vector add in each experimental function, and runs an independent
unsigned arithmetic oracle for 256 runtime input cases per shape on both
variants with UBSan enabled. The aggregate ABI wrappers expose instruction
counts independently of the scalar-slice host exports used for runtime tests.

Cross-compile and inspect code generation for arm64, without executing the
result:

```sh
python3 tools/checks/simd_native_probe/run.py \
  --target aarch64-linux-gnu --output outputs/simd-native-probe-arm64
```

The recorded instruction counts are static function-body counts, including
aggregate ABI register transfers and excluding nop padding. They are useful
for identifying lowering differences, but hardware latency, throughput and
end-to-end application performance require separate measurements.

This probe has no production build entry point, changes no Wasm compiler
flags and requires no SIMD opcode prices. The normal compiler continues
using scalar lowering. The experiment covers only native integer
wrapping addition, with x86-64 and arm64 native instruction matchers.
