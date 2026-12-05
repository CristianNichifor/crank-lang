# Controlled optimization comparison

Native modes share one source snapshot; Direct compares an archived baseline with the candidate.
Native process time includes startup and pipe I/O. Wasm first/fourth guest time excludes module compile/instantiate; these are separate metrics.

| Variant | Bytes | Warm build invocation ms, median [min–max] |
| --- | ---: | ---: |
| native-none | 218712 | 430.968 [426.670–562.464] |
| native-thin | 209400 | 1151.773 [1127.845–1211.652] |
| native-full | 204976 | 1693.125 [1604.821–1826.238] |
| direct-baseline | 57737 | 394.898 [357.591–406.131] |
| direct-candidate | 57422 | 363.670 [344.470–394.456] |

| Input | Mode | Variant | ms, median [min–max] |
| --- | --- | --- | ---: |
| small | process | native-none | 1.006 [0.893–1.048] |
| small | process | native-thin | 1.025 [0.937–1.259] |
| small | process | native-full | 0.975 [0.923–0.989] |
| small | first | direct-baseline | 1.374 [1.196–1.925] |
| small | first | direct-candidate | 1.447 [1.097–2.670] |
| small | fourth | direct-baseline | 0.642 [0.593–0.661] |
| small | fourth | direct-candidate | 0.648 [0.595–0.875] |
| medium | process | native-none | 1.494 [1.362–1.907] |
| medium | process | native-thin | 1.427 [1.288–1.596] |
| medium | process | native-full | 1.409 [1.314–1.628] |
| medium | first | direct-baseline | 6.279 [5.791–8.433] |
| medium | first | direct-candidate | 5.970 [5.658–6.599] |
| medium | fourth | direct-baseline | 1.813 [1.668–2.115] |
| medium | fourth | direct-candidate | 1.819 [1.793–3.627] |
| large | process | native-none | 4.863 [3.766–7.215] |
| large | process | native-thin | 4.646 [3.949–5.866] |
| large | process | native-full | 4.380 [4.263–4.584] |
| large | first | direct-baseline | 25.049 [21.631–27.971] |
| large | first | direct-candidate | 23.089 [20.957–25.634] |
| large | fourth | direct-baseline | 5.861 [5.767–7.446] |
| large | fourth | direct-candidate | 6.280 [5.365–6.402] |

Same-round differences use candidate minus baseline; time ratios use candidate / baseline. Positive differences and ratios above 1 mean more elapsed time. Ranges are observed min–max, not confidence intervals.

| Input | Mode | Candidate versus baseline | Pairs | Delta ms, median [min–max] | Time ratio, median [min–max] |
| --- | --- | --- | ---: | ---: | ---: |
| — | build | native-thin / native-none | 5 | 714.110 [623.328–770.905] | 2.657 [2.108–2.749] |
| — | build | native-full / native-none | 5 | 1252.379 [1178.150–1279.748] | 3.841 [3.247–3.969] |
| — | build | direct-candidate / direct-baseline | 5 | -3.519 [-61.334–0.369] | 0.991 [0.849–1.001] |
| small | process | native-thin / native-none | 5 | 0.044 [0.005–0.253] | 1.043 [1.005–1.252] |
| small | process | native-full / native-none | 5 | -0.017 [-0.064–0.030] | 0.983 [0.939–1.033] |
| small | first | direct-candidate / direct-baseline | 5 | 0.035 [-0.828–1.474] | 1.025 [0.570–2.232] |
| small | fourth | direct-candidate / direct-baseline | 5 | 0.056 [-0.039–0.213] | 1.094 [0.939–1.323] |
| medium | process | native-thin / native-none | 5 | -0.074 [-0.523–0.110] | 0.946 [0.726–1.074] |
| medium | process | native-full / native-none | 5 | -0.076 [-0.552–0.134] | 0.949 [0.710–1.090] |
| medium | first | direct-candidate / direct-baseline | 5 | -0.503 [-2.208–0.320] | 0.919 [0.738–1.051] |
| medium | fourth | direct-candidate / direct-baseline | 5 | -0.019 [-0.314–1.959] | 0.989 [0.852–2.174] |
| large | process | native-thin / native-none | 5 | -0.451 [-3.266–1.004] | 0.923 [0.547–1.234] |
| large | process | native-full / native-none | 5 | -0.586 [-2.785–0.604] | 0.879 [0.614–1.160] |
| large | first | direct-candidate / direct-baseline | 5 | -1.915 [-3.191–0.178] | 0.923 [0.886–1.007] |
| large | fourth | direct-candidate / direct-baseline | 5 | 0.098 [-1.070–0.555] | 1.016 [0.856–1.095] |

| Variant | Large-input whole-process peak RSS (Linux KiB) |
| --- | ---: |
| native-none | 3292 |
| native-thin | 3324 |
| native-full | 3332 |
| direct-baseline | 64152 |
| direct-candidate | 64340 |

Warm unmanaged caches; seeded paired rounds, not cold compilation or confidence intervals.
Build invocation includes source checking/emission, object reuse and relinking. LTO mode can change both runtime code and link cost.
Native stdin uses a pipe; exact output/status are checked, but native consumed bytes are not observed. Wasm consumed bytes and every warmup result are checked.
Direct differences include compiler changes between the pinned commits; they are not an isolated single-pass causal estimate.
RSS is one separate checked large-input first-call/process observation using Linux wait4 of the exact target child. It includes Node/GC overhead, is outside timing samples and is not live parser heap usage.
No real ARM64 or universal speedup claim. Exact samples, commands, archives and hashes are in raw.json.
