# Controlled optimization comparison

Native modes share one source snapshot; Direct compares an archived baseline with the candidate.
Native process time includes startup and pipe I/O. Wasm first/fourth guest time excludes module compile/instantiate; these are separate metrics.

| Variant | Bytes | Warm build invocation ms, median [min–max] |
| --- | ---: | ---: |
| native-none | 218648 | 404.237 [394.263–417.653] |
| native-thin | 209328 | 1056.915 [1011.583–1073.935] |
| native-full | 204912 | 1526.391 [1502.600–1603.093] |
| direct-baseline | 57422 | 341.001 [326.692–380.212] |
| direct-candidate | 56377 | 338.377 [321.416–361.909] |

| Input | Mode | Variant | ms, median [min–max] |
| --- | --- | --- | ---: |
| small | process | native-none | 0.886 [0.870–1.020] |
| small | process | native-thin | 0.859 [0.789–0.960] |
| small | process | native-full | 0.912 [0.836–0.940] |
| small | first | direct-baseline | 1.187 [1.052–1.528] |
| small | first | direct-candidate | 1.120 [1.041–1.257] |
| small | fourth | direct-baseline | 0.560 [0.523–0.612] |
| small | fourth | direct-candidate | 0.578 [0.504–0.625] |
| medium | process | native-none | 1.267 [1.214–2.010] |
| medium | process | native-thin | 1.251 [1.172–1.280] |
| medium | process | native-full | 1.307 [1.216–1.360] |
| medium | first | direct-baseline | 5.766 [5.250–6.039] |
| medium | first | direct-candidate | 5.337 [4.667–5.724] |
| medium | fourth | direct-baseline | 1.629 [1.499–1.665] |
| medium | fourth | direct-candidate | 1.724 [1.610–2.170] |
| large | process | native-none | 4.152 [4.101–5.297] |
| large | process | native-thin | 3.766 [3.503–4.559] |
| large | process | native-full | 3.932 [3.660–4.294] |
| large | first | direct-baseline | 25.057 [22.386–31.399] |
| large | first | direct-candidate | 21.456 [19.787–22.658] |
| large | fourth | direct-baseline | 5.753 [5.266–6.832] |
| large | fourth | direct-candidate | 5.572 [4.816–5.721] |

Same-round differences use candidate minus baseline; time ratios use candidate / baseline. Positive differences and ratios above 1 mean more elapsed time. Ranges are observed min–max, not confidence intervals.

| Input | Mode | Candidate versus baseline | Pairs | Delta ms, median [min–max] | Time ratio, median [min–max] |
| --- | --- | --- | ---: | ---: | ---: |
| — | build | native-thin / native-none | 5 | 651.208 [593.930–679.672] | 2.605 [2.422–2.724] |
| — | build | native-full / native-none | 5 | 1108.738 [1102.121–1199.078] | 3.811 [3.655–3.968] |
| — | build | direct-candidate / direct-baseline | 5 | 4.959 [-53.256–20.907] | 1.015 [0.860–1.061] |
| small | process | native-thin / native-none | 5 | -0.045 [-0.144–0.090] | 0.949 [0.859–1.104] |
| small | process | native-full / native-none | 5 | 0.039 [-0.108–0.043] | 1.045 [0.894–1.049] |
| small | first | direct-candidate / direct-baseline | 5 | -0.011 [-0.408–0.070] | 0.989 [0.733–1.059] |
| small | fourth | direct-candidate / direct-baseline | 5 | 0.025 [-0.109–0.070] | 1.043 [0.822–1.134] |
| medium | process | native-thin / native-none | 5 | -0.095 [-0.736–0.002] | 0.925 [0.634–1.002] |
| medium | process | native-full / native-none | 5 | 0.003 [-0.672–0.112] | 1.002 [0.666–1.089] |
| medium | first | direct-candidate / direct-baseline | 5 | -0.476 [-0.702–-0.043] | 0.919 [0.884–0.993] |
| medium | fourth | direct-candidate / direct-baseline | 5 | 0.189 [-0.019–0.505] | 1.114 [0.988–1.304] |
| large | process | native-thin / native-none | 5 | -0.512 [-1.243–0.407] | 0.877 [0.765–1.098] |
| large | process | native-full / native-none | 5 | -0.313 [-1.172–0.142] | 0.925 [0.779–1.034] |
| large | first | direct-candidate / direct-baseline | 5 | -3.601 [-8.741–-1.120] | 0.856 [0.722–0.950] |
| large | fourth | direct-candidate / direct-baseline | 5 | -0.208 [-1.241–-0.032] | 0.963 [0.818–0.994] |

| Variant | Large-input whole-process peak RSS (Linux KiB) |
| --- | ---: |
| native-none | 3356 |
| native-thin | 3364 |
| native-full | 3376 |
| direct-baseline | 64508 |
| direct-candidate | 64988 |

Warm unmanaged caches; seeded paired rounds, not cold compilation or confidence intervals.
Build invocation includes source checking/emission, object reuse and relinking. LTO mode can change both runtime code and link cost.
Native stdin uses a pipe; exact output/status are checked, but native consumed bytes are not observed. Wasm consumed bytes and every warmup result are checked.
Direct differences include compiler changes between the pinned commits; they are not an isolated single-pass causal estimate.
RSS is one separate checked large-input first-call/process observation using Linux wait4 of the exact target child. It includes Node/GC overhead, is outside timing samples and is not live parser heap usage.
No real ARM64 or universal speedup claim. Exact samples, commands, archives and hashes are in raw.json.
