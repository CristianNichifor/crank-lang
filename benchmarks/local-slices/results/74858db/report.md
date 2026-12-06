# Direct local slice comparison

Full export calls, including construction/reads/checks/cleanup/markers. Negative deltas favor candidate.

| Call | Function | Baseline median ms | Candidate median ms | Paired delta median [min, max] ms |
| --- | --- | ---: | ---: | ---: |
| first | control | 0.3845 | 0.3756 | -0.0136 [-0.1257, 0.0714] |
| first | benchmark | 12.9374 | 13.5010 | 0.4946 [-1.2963, 2.6249] |
| first | clone_benchmark | 16.4861 | 15.9328 | -0.9503 [-1.8585, 1.5607] |
| fourth | control | 0.2460 | 0.2447 | 0.0020 [-0.2001, 0.0887] |
| fourth | benchmark | 4.6061 | 4.6600 | 0.0889 [-0.1277, 0.5048] |
| fourth | clone_benchmark | 6.8868 | 6.9592 | 0.1264 [-0.3189, 0.6121] |

| Variant/function | Separate first-call process peak RSS KiB |
| --- | ---: |
| baseline/control | 53432 |
| baseline/benchmark | 58968 |
| baseline/clone_benchmark | 59272 |
| candidate/control | 53544 |
| candidate/benchmark | 58860 |
| candidate/clone_benchmark | 59624 |

| Variant | Module bytes | Initial/maximum Wasm pages |
| --- | ---: | --- |
| baseline | 44960 | {'page_bytes': 65536, 'initial_pages': 2, 'maximum_pages': None, 'initial_bytes': 131072, 'maximum_bytes': None} |
| candidate | 44916 | {'page_bytes': 65536, 'initial_pages': 2, 'maximum_pages': None, 'initial_bytes': 131072, 'maximum_bytes': None} |

Nine seeded adjacent compiler pairs per group. Ranges are observations, not confidence intervals.
Control is raw and never subtracted. First/fourth are fresh processes/instances with zero/three checked warmups.
Compile/instantiate and process times remain separate raw fields. Wasmtime is untimed validation only.
Static diagnostics are not dynamic counts or causal evidence. Separate first-call RSS is whole-process.
