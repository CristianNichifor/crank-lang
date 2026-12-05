# Paired native object-cache build experiment

Five empty-object-cache builds, each followed by a warm-cache rebuild, on clean commit `3ddf8b8`. Same source, toolchain, flags and output path; OS caches remain unmanaged. Timings cover the complete build command, including frontend work and linking. No LTO is enabled.

| Round | Empty object cache (ms) | Warm object cache (ms) | Reduction |
| --- | ---: | ---: | ---: |
| 1 | 2399.853 | 499.907 | 79.17% |
| 2 | 2206.687 | 487.617 | 77.90% |
| 3 | 2317.926 | 556.919 | 75.97% |
| 4 | 2184.151 | 459.599 | 78.96% |
| 5 | 2243.103 | 456.993 | 79.63% |

Median paired reduction: 78.96%.

Every empty-cache build recorded eight misses; every warm build recorded eight hits. All ten executable hashes matched. Each executable produced the exact large-input parser output outside the build timer. Source pins were rechecked afterward. This compares cache states within the new compiler, not against historical monolithic compilation. Fixed cold-then-warm order and five pairs limit generalization.

The archived driver records its own hash. Its absolute repository/output paths reflect the measurement environment; it refuses an existing output directory. An initial setup attempt failed its Python import before any build or timing; only the corrected complete run is recorded here.
