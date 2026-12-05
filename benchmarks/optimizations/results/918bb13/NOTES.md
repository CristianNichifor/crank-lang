# Optimization checkpoint 918bb13

Measured clean commit `918bb13ccc0375774b8318e3d426d55e27e3c2db` against Direct
baseline `fddf64acd8321a3d86fa135a2562facba5f40cd6`. Native none/thin/full use the
same candidate. Parser and all core library source bytes are unchanged.

Five seeded rounds: 25 build samples, 105 execution samples and 90 checked
warmups. Verification and measurement preflight each checked 1,139 calls.
Mandatory Linux wait4 RSS was collected separately for all five artifacts.
Workers were idle; the owner authorized a quiet machine. No machine-wide CPU
isolation: powersave governor, turbo enabled, load 3.48 before / 3.75 after.
Observed min/max are not confidence intervals. No samples were removed.

Large-input paired median time ratios (candidate/baseline): native ThinLTO
0.923, full LTO 0.879; Direct first call 0.923, fourth call 1.016. Native full
LTO warm build ratio is 3.841. Runtime gains are not uniform, and warmed Direct
has no demonstrated improvement. LTO remains explicitly opt-in. AST-copy paired
median compile_path reductions are 17.81% (parser) and 18.78% (owning-key example).
RSS differences are single whole-process observations, not live heap reductions.

The full gate passed 1,136/1,136, 116 sanitizer fixtures and 604 differential entry
comparisons over 151 supported fixtures, zero unsupported. Compiler units passed;
569 methods were discovered separately. Separate optimized Thin/full LTO owner
probes passed ASan/UBSan/LSan with three calls each. The initial gate was stopped
after 14 seconds for an independently discovered LLD symlink-driver bug; it
provides no pass evidence. The fixed regression and second gate passed.

Reproduce from the repository root at the pinned commit (Python 3.12+; Clang,
LLD and Node identities are in raw.json):

```sh
python3 benchmark_optimizations.py verify --output-dir /tmp/optimization-reproduction
python3 benchmark_optimizations.py measure --output-dir /tmp/optimization-reproduction --samples 5
```

Run only after tests/builds are stopped. Baseline history must be available.
The AST script is preserved byte-for-byte; its ROOT is the original workspace
path. Relocate that constant for another checkout and record the changed harness
hash before reproducing. Reference IR files and executable/source snapshots
remain at the original /tmp paths recorded in the raw evidence; they are not
embedded here. Sources are reconstructible from the two commits. Native debug
paths can change artifact hashes and sizes across output directories.

The original report is rendered byte-for-byte by the pinned harness. Evidence
hashes are in SHA256SUMS. No ARM64 execution, raw C ABI extension or general
allocator plugin claim is established by this checkpoint.
