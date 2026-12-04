# Freestanding checksum benchmark

9 randomized paired rounds, 1,048,576 samples per call. Every warm batch used 32 checked calls. Times are median [min–max].

| Variant | Build ms | Bytes | Node compile ms | Node instantiate ms | First call ms | Warm ms/call |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| unified-direct-wasm | 110.176 [100.631–179.059] | 590 | 0.173 [0.134–0.386] | 0.021 [0.018–0.051] | 46.906 [40.188–53.968] | 3.024 [2.843–3.724] |
| unified-clang-wasm | 206.841 [164.434–209.371] | 5,583 | 0.132 [0.113–0.243] | 0.036 [0.032–0.046] | 5.992 [5.415–7.240] | 2.600 [2.383–3.002] |
| unified-native | 228.583 [202.753–286.591] | 31,920 | — | — | 2.606 [2.291–2.726] | 2.381 [2.232–2.587] |
| handwritten-c-native | 60.797 [54.491–92.358] | 17,104 | — | — | 2.603 [2.348–2.947] | 2.516 [2.156–3.100] |

Median paired direct-to-Clang Wasm warm time ratio 1.17×.

Tools were Node v25.1.0 (V8 14.1.146.11-node.11), Python 3.14.7, and clang version 22.1.8. Clang variants used `-O2` and the direct emitter used its production settings.

Coordinator-approved project quiet window. Unrelated machine activity is uncontrolled. OS caches are left warm and unflushed after verification. Worker processes are fresh.

Build measures the command through exit, including the Unified front end and artifact output where applicable. Bytes and hashes cover full as-built artifacts. Clang debug sections can contain per-build paths.

Node reads the file before timing WebAssembly compilation and instantiation. First call uses a fresh instance or a freshly loaded native library. Warm batches include the Node or ctypes call boundary and result capture, with checksum comparisons outside the batch timer. Engine tiering can continue during warm calls.

This generated-sample kernel exercises scalar arithmetic and control flow. Its timings do not characterize parsing, collection handling, or general application workloads.

Exact commands, version strings, hashes, checksums and individual timings are in `raw.json`.
