# Warm-runtime experiment at 9978d44

Measured source: `9978d44e1daa610677c8dfbf987c1197155e74c4`; Direct baseline:
`638735c697dded21749cacbb80c22fe10c332760`. Both were pinned before quiet timing.
Candidate 9978d44 enabled immediate-try push fusion by default. **The final
implementation makes it opt-in and OFF by default**, because confirmation found
a medium-input warmed regression. Both initial and confirmation results are
retained unchanged. No universal speedup or memory-footprint claim is made.

## Findings

Initial five-round paired medians: large Direct first-call time ratio 0.856,
fourth-call 0.963; medium fourth-call 1.114. Nine further predeclared confirmation
pairs gave medium fourth-call 1.176 and large 0.953. Several ranges cross parity.
The default parser module byte-matches baseline; explicit fusion byte-matches
the measured candidate. The option changes no function/error-result ABI.

Counter-only medium fourth-call evidence shows 33,091 fewer memory fills and
1,058,912 fewer filled bytes. Memory copies are unchanged. These operation counts
are supporting evidence, not timings or an explanation of the warmed regression.
V8 tiering or other runtime causes have not been established.

Native resident-input timing includes fresh Arena creation, parsing, summary and
cleanup; input loading, validation and textual output lie outside the C clock.
It is not the CLI/process metric. Candidate large medians are 2.7903 ms without
LTO and 2.5581 ms with full LTO; the paired full/none ratio is 0.9168 with a range
crossing parity. **Same-mode native control generated C and ELF .text bytes,
addresses, offsets and sizes are identical**, yet the none control ratio moved
to 0.9153. That cannot establish a native compiler improvement or static .text
layout effect; runtime/environment variation is unresolved.

## Counts and validation

CLI: 1,139 preflight calls, 25 build samples, 105 execution samples and 90 checked
warmups over five rounds. Resident verification: 988 checked calls across four
artifacts. Resident measurement: 60 jobs, each with three checked warmups and
five timed calls (180 warmups, 300 timed); five job medians per cell are the
statistical units. Confirmation: 36 fourth-call samples, 108 checked warmups.
Nine separate whole-process RSS observations were collected (five CLI, four
resident). RSS includes Node/runner/input/runtime storage, not live parser heap.
Temporary collector executables were cleaned up after successful in-process
postchecks; preserved collector source/binary hashes were independently audited.

The fused candidate full gate passed 1,136/1,136, compiler units (586 separately
discovered), 116 native sanitizer fixtures and 604 differential entries across
151 supported fixtures, zero unsupported. The final opt-in/default-boundary gate
has separate validation evidence. Additional four-engine probes cover pending
owner cleanup after a later argument failure and ordinary stored/returned/equal
!void results. Public !void exports and function pointers remain unsupported.

## Reproduction and provenance

At measured commit 9978d44, use:

```sh
python3 benchmark_optimizations.py verify --output-dir /tmp/warm-cli --baseline 638735c
python3 benchmark_optimizations.py measure --output-dir /tmp/warm-cli --baseline 638735c --samples 5
python3 benchmark_config_resident.py verify --output-dir /tmp/resident-none --lto none
python3 benchmark_config_resident.py verify --output-dir /tmp/resident-full --lto full
```

On the final opt-in compiler, add `--candidate-fuse-try-push` to both CLI verify
and measure to study fusion explicitly. Resident/confirmation drivers are
preserved byte-for-byte; relocate their hardcoded ROOT/input/output paths before
reproduction and record their new hashes. Run timed drivers only in a quiet
window. Tool/source/artifact/input hashes and exact commands are in raw records.
Historical reports use their pinned commit's renderer. Build debug paths can
change whole-file artifact hashes across output directories.

The counter scripts use cwd for compiler imports and hardcoded output paths
which can overwrite data: reproduce only in isolated extracted source roots and
fresh output locations. **Counter metadata.commit is a hardcoded label and is
stale for the candidate.** Identity is instead established by original.wasm
matching the separately verified CLI artifact hashes and frozen source snapshots.
The baseline digest is 1cd4ef1810c1a1bcbf5928f917d98472322fe84a1d84011c6b2b6633b4ebbf08;
candidate e9c6790239d1615f962e1bba4da6517e6ccafdaa7ef2bb6d4bbb7d6007ad4bfc.
The clock-free runner checks all four statuses, complete input consumption and
exact output, then takes the fourth-call counter delta. It does not execute the
sampling/timing main of profile_error_results.py.

Workers were idle during timing. This was project-quiet, not CPU-isolated;
governor/turbo/load snapshots are preserved. No machine settings were changed.
Both benchmark suites and the confirmation were independently audited for order,
pairing, ranges, exact report rendering, source/tool/artifact pins and RSS.
