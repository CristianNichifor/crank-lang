# Resident-input paired results

Each observation is the median of five checked evaluator calls after three checked warmups; five paired rounds. Native C CLOCK_MONOTONIC excludes input acquisition, process startup, report validation and printing. Fresh Arena creation, parsing, summary and cleanup are included.

| Input/mode/compiler | Median ms [min–max round medians] |
| --- | ---: |
| small/none/baseline | 0.0356 [0.0343–0.0383] |
| small/none/candidate | 0.0371 [0.0348–0.0384] |
| small/full/baseline | 0.0353 [0.0319–0.0375] |
| small/full/candidate | 0.0349 [0.0311–0.0361] |
| medium/none/baseline | 0.3451 [0.3136–0.3499] |
| medium/none/candidate | 0.3333 [0.2944–0.3419] |
| medium/full/baseline | 0.3044 [0.3018–0.3129] |
| medium/full/candidate | 0.3097 [0.2931–0.3344] |
| large/none/baseline | 2.9924 [2.8996–3.4732] |
| large/none/candidate | 2.7903 [2.5838–3.0053] |
| large/full/baseline | 2.5796 [2.3305–2.8543] |
| large/full/candidate | 2.5581 [2.3703–2.7951] |

| Input | Candidate / baseline | Paired time ratio [min–max] |
| --- | --- | ---: |
| small | none/candidate / none/baseline | 1.0169 [0.9945–1.0554] |
| small | full/candidate / full/baseline | 0.9840 [0.9618–1.0110] |
| small | full/candidate / none/candidate | 0.9179 [0.8415–1.0368] |
| medium | none/candidate / none/baseline | 0.9632 [0.9388–1.0761] |
| medium | full/candidate / full/baseline | 1.0109 [0.9710–1.0688] |
| medium | full/candidate / none/candidate | 0.9619 [0.8571–1.0038] |
| large | none/candidate / none/baseline | 0.9153 [0.8635–0.9502] |
| large | full/candidate / full/baseline | 0.9917 [0.8304–1.1994] |
| large | full/candidate / none/candidate | 0.9168 [0.8312–1.0341] |

| Mode/compiler | Whole-process peak RSS KiB |
| --- | ---: |
| none/baseline | 3216 |
| none/candidate | 3336 |
| full/baseline | 3380 |
| full/candidate | 3360 |

RSS is one separate first-call whole-process observation, not live parser heap. Ranges are observed bounds, not confidence intervals. Native compiler code is unchanged by the Direct-only optimization, so same-mode baseline/candidate is a control for noise and layout/tool effects. Full/none comparison changes native flags. No CLI-throughput or cross-language claim follows from these resident timings.
