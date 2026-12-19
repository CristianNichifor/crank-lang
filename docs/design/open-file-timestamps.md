# Modification time of an open file

Status — private adapter prototype. Public API and guest ABI still require review.

## Proposed representation

A query of a borrowed `FileAccess` obtains the modification time of the
held regular file. It uses descriptor metadata and preserves the sequential
position, contents, rights and ownership of the file. The prototype treats
other file types as unavailable. It preserves the resolution of the provider;
no filesystem can promise that every timestamp has nanosecond precision.

Use signed `i64` nanoseconds since 1970-01-01 00:00 UTC, consistent with the
existing `time.since_epoch` and `time.Duration` representation. The span
covers September 1677 to April 2262. Out-of-range timestamps are unavailable.
A pre-epoch value such as `-1` is legitimate. Keep status distinct from the
value in the host ABI, with 0 for success, -1 for query failure, -2 for
unavailable or out-of-range values and -5 for permission denial. Write the
output only on success. If a provider reports overflow while obtaining
the metadata itself, the adapter also returns unavailable. This covers
POSIX and Node `EOVERFLOW`, Windows `ERROR_ARITHMETIC_OVERFLOW` and
[WASI preview 1 overflow](https://raw.githubusercontent.com/WebAssembly/wasi-libc/main/libc-bottom-half/headers/public/wasi/wasip1.h).
An invalid descriptor still reports query failure.

A public API might return a `time.Duration` and
reuse `fs.Error` variants, as with the other metadata queries.

This scope covers modification time. Access time can be changed by reading and
creation time has differing availability across hosts. POSIX status-change
time records changes to metadata and needs its own meaning.

## Prototype

- [Native C](../../runtime/c/c_file_time_runtime.h) obtains `st_mtim` (Linux)
  or `st_mtimespec` (macOS) with `fstat`, retries interruption and checks the
  exact signed-nanosecond range before multiplying seconds. The header is
  currently only used by a test probe.
- [Interpreter](../../crank_lang/interpreter/os_dirs.py) uses the integer
  `os.fstat(handle).st_mtime_ns` result. The private Node adapter in
  [wasm-node-files.mjs](../../runtime/js/wasm-node-files.mjs) uses
  `fstatSync(handle, {bigint: true}).mtimeNs`. Both require regular-file
  classification and report unavailable when metadata or range is unknown.
  On Windows, Node 24.11.1 reported −123456800 ns as 4294967295876543200 ns.
  The difference is exactly 2³² seconds. The adapter reports unavailable for
  Windows values in [2³¹, 2³²) seconds, including genuine dates in that range,
  because it cannot distinguish them from wrapped negative seconds.
- The Microsoft CRT probe uses `_get_osfhandle` with a temporary thread-local
  invalid-parameter handler for closed descriptors. On disk handles it reads
  both attributes and the last-write FILETIME using `GetFileInformationByHandle`.
  It rejects directories and devices and checks both signed nanosecond limits
  before scaling. The test compares read-only and write-only queries to the
  filesystem's actual timestamp, allowing metadata denial for a write-only
  handle. This path still needs verification on a Windows machine.

## Descriptor lifetime

The interpreter and Node probe validate the descriptor as a nonnegative
signed 32-bit integer before asking the host. An interrupted metadata call
retries on the same descriptor, just as in the POSIX adapter. The caller
must keep the descriptor open throughout the query, including retries.

A descriptor number can refer to a different object after close or
duplication into that slot. Each query obtains fresh metadata. The tests
replace a live slot with a duplicate, then check the timestamp and cursor
of the surviving description independently of its original descriptor.

## WASI preview 1 representation gap

The modification time at byte 48 of `fd_filestat_get` is an unsigned
64-bit count of nanoseconds. A local Linux probe set a file's mtime to
`-123456789`. The results from Python `os.fstat` and the private Node
`fstatSync` adapter were exactly `-123456789`. Node WASI returned success and
`18446744073586094827` (`2^64 - 123456789`). This raw value can equally encode
a positive time outside the signed range. The prototype rejects it as
unavailable, preserving the output slot.

For nonnegative in-range timestamps, the probe can convert the unsigned
value exactly. Hosts might reject a pre-epoch stat or clamp it to a nonnegative
value, and clamping cannot be identified from the returned value alone.
On Linux, Wasmtime 51.0.0 returned success and zero for both `-123456789`
and `-1` ns. The returned timestamp is indistinguishable from the actual
epoch. This limits portable signed queries through preview 1. A hosted
custom provider can expose signed values directly through a future guest ABI.

## Validation and decisions before integration

The [test probe](../../tests/support/fs-timestamps-probe.c) and
[focused tests](../../tests/test_fs_timestamps.py) exercise native conversion
at both signed endpoints, real read-only and write-only held-file queries,
position preservation across adjacent reads, replacement of the original path
where the platform permits it, invalid and closed handles, nonregular files,
permission errors and absent or out-of-range metadata. The WASI probe also
checks `fd_read` before and after the stat, a closed descriptor, ordinary
positive time and wrapped negative time on Node.

Windows and macOS still need actual host verification. The prototype adds no
compiler intrinsic or import. The next design review needs to settle how
WASI hosts express unsupported pre-epoch times, the signed output ABI and
whether the API is a separate `modified` query or the beginning of a metadata
record. After approval, wire the compiler, effect/permissions and reachable
runtime paths and measure the unused-query cost on existing workloads.
