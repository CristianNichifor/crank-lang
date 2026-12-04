# Literal-shift compiler comparison

Baseline `78d6b11c60c1`, candidate `ce922482c294`. Both snapshots used the same freestanding checksum source and flags.

9 paired rounds, 1,048,576 generated samples per call, 4 checked warmups and 32 checked timed calls per batch. Times show median [min–max].

| Variant | Standard module bytes | Build ms | Node compile ms | Node instantiate ms | First call ms | Warm ms/call |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| baseline-direct | 590 | 95.404 [86.717–118.529] | 0.114 [0.103–0.201] | 0.016 [0.015–0.024] | 39.922 [37.342–42.893] | 2.600 [2.470–2.685] |
| candidate-direct | 536 | 92.470 [82.253–122.017] | 0.123 [0.101–0.409] | 0.039 [0.016–0.053] | 29.403 [26.521–33.765] | 2.710 [2.523–3.545] |
| baseline-clang | 199 | 166.612 [150.984–234.256] | 0.115 [0.102–0.362] | 0.029 [0.029–0.057] | 5.202 [4.764–5.530] | 2.170 [2.127–2.439] |
| candidate-clang | 199 | 180.187 [152.283–239.059] | 0.130 [0.107–0.330] | 0.032 [0.028–0.080] | 5.587 [5.044–7.144] | 2.239 [2.036–2.396] |

| Paired baseline ÷ candidate | First call | Warm batch |
| --- | ---: | ---: |
| direct | 1.35× [1.17–1.58] | 0.95× [0.71–1.03] |
| clang | 0.90× [0.77–1.03] | 0.99× [0.92–1.14] |

Baseline Direct Wasm matches the archived 590-byte artifact exactly. Both Clang controls match the archived standard sections after excluding custom sections such as debug information.

Tools were Node v25.1.0 (V8 14.1.146.11-node.11), Python 3.14.7, and clang version 22.1.8. Clang controls used `-O2`.

Coordinator-approved project quiet window. Unrelated machine activity is uncontrolled. OS caches are left warm and unflushed after verification. Worker processes are fresh.

Build time covers a fresh compiler command through exit. Node compilation and instantiation are separate. Warm calls include the JS boundary and result capture, with exact comparisons outside the batch timer. Engine tiering can occur during the calls. These timings do not identify a tiering or OSR mechanism.

The checksum exercises a fixed scalar kernel. Git archives, section and artifact hashes, exact commands, paired observations and version strings are recorded in `raw.json`.
