# Kind of an open file

Status: built.

- Built: `fs.kind` with `Kind.Regular` and `Kind.Other` (#242), [core/fs.crk](../../core/fs.crk).
  `fs.metadata` joins it with size and time ([file metadata](../reference/file-metadata.md)).

The text below is the proposal that was reviewed first. The part about concurrent reads is in
[threads and task I/O](threads-and-task-io.md#t3a-guarded-read-pairs).

## Motivation

[FileAccess](../../core/host.crk) owns an open descriptor and records its
read and write rights. [fs.size](../../core/fs.crk) already queries the held
object without requiring either right. Directory-relative file opens admit
regular files, while `fs.open_path` follows links and can admit special files
such as FIFOs on native hosts. `dir.Kind` describes a name in a directory listing,
where a symbolic link is reported as a link. An open-file query describes the
held object even after its original name has been moved or replaced.

[Task I/O](threads-and-task-io.md#32-two-ways-to-wait) also requires
positive regular-file classification and reliable identity before dispatching
independent reads. Both are currently missing from the task dispatch path.

## Proposed public API

Prefer the two-way classification in `core:fs`, with these declarations
(proposed syntax):

```crk
pub enum Kind { Regular, Other }
impl Equal for Kind from fields
export fn kind(file: ref host.FileAccess) -> Error!Kind
```

- `Regular` means the provider positively identifies the held object as a
  regular file.
- `Other` means the provider positively identifies a different file type.
- If classification is unavailable or the provider reports an unknown type,
  return `fs.Error.Unavailable`.

Borrowing `FileAccess` gives sufficient authority for this query. It preserves
ownership, rights, contents and the sequential I/O position. The guest needs no
allocation, path lookup or additional open. A call may fail on either a
read-only or write-only handle, subject to the same host's actual permissions.
The existing `files` permission covers the effect and reachable calls are
rejected in freestanding code. No new permission is needed.

A small scalar result avoids committing to the representation of file size,
timestamps and identity as a record. The alternative is a `Metadata` record
with `kind: Kind` and `size: u64`, returned by a borrowed `fs.metadata` call.
A single descriptor-stat operation can provide both values, but the record
needs an ABI for multiple results and a definition of size for special files.

Keep `fs.size` and `dir.Kind` as they are. Before extending the enum, decide
how FIFOs, sockets, devices and other types map across providers and account
for exhaustive matches. A later metadata record also needs explicit field
availability, timestamp epoch, unit, signedness and precision (including
pre-epoch values), the distinction between creation and status-change times,
and a consistency contract for fields obtained from one stat operation.

## Proposed host contract

Reserve the `host_file_kind(handle: i32) -> i32` intrinsic for core. Its private
Wasm import is `env.file_kind`, with the same signature.

| Status | Meaning | `fs.kind` result |
| --- | --- | --- |
| `0` | Regular file | `Kind.Regular` |
| `1` | Known other type | `Kind.Other` |
| `-1` | Query failed | `Error.ReadFailed` |
| `-2` | Provider or classification unavailable | `Error.Unavailable` |
| `-5` | Permission denied | `Error.PermissionDenied` |
| Any other signed i32 | Unrecognized response | `Error.ReadFailed` |

Reuse the existing `ReadFailed` variant of `fs.Error` for query failures.
An experimental implementation with a separate `KindFailed` variant grew the
existing `fs-metadata` fixture, which does not call `fs.kind`, by 46 bytes of
Direct Wasm and 32 bytes of Clang Wasm and added a native error string. Reusing
`ReadFailed` avoids that additional error variant and preserves existing
exhaustive matches of `fs.Error`. The wrapper maps the table explicitly
because the existing `fs.cause` also recognizes
path-operation statuses. A negative descriptor, including `-1`, is invalid for
this call. Closed or otherwise invalid descriptors must fail. A supported
adapter returns only the listed statuses. For JavaScript callbacks preserve the
existing synchronous signed-i32 validation, including rejection of promises
and out-of-range values. A missing callback returns `-2`.

## Implementation routes

The existing `host_file_size` scalar path provides a model for the compiler
and runtime changes.

| Layer | Route |
| --- | --- |
| Native Linux and macOS | [c_files_runtime.h](../../runtime/c/c_files_runtime.h) uses descriptor `fstat` for size. Query mode on the held descriptor, retry interruption, and map a positive regular or other type and errors to the status table. |
| Native Windows | The same header uses `_fstat64`. Validate classification of disk files and non-disk handles on Windows, using an additional handle-type query if needed, and map errors. |
| Interpreter | [runtime.py](../../crank_lang/interpreter/runtime.py) already uses `os.fstat`. Classify its mode and translate failures. |
| Clang/private Wasm | Add the scalar import and wrapper in `c_files_runtime.h` and [wasi_target.py](../../crank_lang/backends/shared/wasi_target.py). Wire C builtin lowering. |
| Direct/private Wasm | Extend the I/O intrinsic, import and single-handle lowering tables in [direct_wasm.py](../../crank_lang/backends/direct_wasm/direct_wasm.py) and [direct_wasm_io.py](../../crank_lang/backends/direct_wasm/direct_wasm_io.py). |
| Node / custom hosts | [wasm-node-files.mjs](../../runtime/js/wasm-node-files.mjs) already uses descriptor `fstatSync`. Add optional synchronous `io.files.kind(handle)` and adapt it in [wasm-runtime.mjs](../../runtime/js/wasm-runtime.mjs). Only classify a known type. |
| WASI preview 1, both emitters | [c_wasi_files_runtime.h](../../runtime/c/c_wasi_files_runtime.h) and [wasi_files.py](../../crank_lang/backends/direct_wasm/wasi_files.py) already obtain `fd_filestat_get` on held descriptors. Classify the filetype byte at offset 16 (regular = 4, unknown = 0), translate permission errors, and retain existing filestat rights on reads and writes. Verify known filetypes and error mapping on Node WASI and Wasmtime. Add `file_kind` to `wasi_target.py`'s served imports. |
| Shared compiler | Register the reserved intrinsic, its one-i32-argument/i32-result signature, `files` permission, host effect and profile checks alongside `host_file_size` in the builtin registry, frontend and `semantics/host_uses.py`. Audit all consumers. Document the approved contract in SPEC, HOST-ABI and reference docs. |

Existing platform gaps remain relevant to validation. `test_fs_metadata.py`
is listed in the Windows exclusion inventory and the macOS Clang Wasm metadata
case has a known file-access issue. Node's descriptor-relative traversal also
depends on Linux `/proc/self/fd`. Actual Windows native and macOS Node/Clang
results are needed. Windows native positional reads currently fail independently
of the kind query.

## Relationship to concurrent reads

The regular-file predicate is only one part of the proof of independence. A
separate internal identity query must establish equality of held objects over
a known lifetime and within one comparison domain. POSIX native descriptor
`st_dev` and `st_ino` are candidate fields. WASI already compares device and
inode for its open-race checks, but trusting those fields for dispatch requires
provider-specific validation. Windows and custom host identity need separate
contracts. Share the low-level descriptor-stat operation where possible.

Dispatch only if both held objects are positively regular, both identity
queries succeed, their identities are provably distinct in the same comparison
domain, and buffer and effect facts establish independence. Equal or unknown
identities, unknown kinds, query failures and conflicts require caller
execution. The first dispatch slice covers reads only and preserves spawn
argument and inline effect ordering. C3 leaves task eligibility unchanged.

## Validation before landing an implementation

- Extend the [metadata fixture](../../tests/fixtures/fs-metadata.crk) and
  [metadata tests](../../tests/test_fs_metadata.py). Query read-only, write-only
  and append handles. Assert `Regular`, unchanged cursor through adjacent
  reads and writes, successful size and resize, exact output and cleanup.
  Run all four backends and both WASI emitters under Node WASI and Wasmtime.
- On platforms permitting rename/replacement of held files, replace the original
  name and check that `kind` still describes the old descriptor. Where the
  provider follows links for `fs.open_path`, test read-open through a symbolic
  link to a regular file. On a suitable native POSIX host,
  open a known character device or a FIFO with a coordinated writer and bounded
  timeout; expect `Other`. Use controlled provider fixtures for unavailable
  types and cleanup on failure.
- Exercise missing callback, denial, invalid or closed handle, unknown filetype
  and unexpected status, including handle `-1`, through the raw host boundary
  and the typed wrapper. Check cursor preservation on failure. Reject raw
  intrinsic use outside core, wrong argument types, use after close, invalid
  borrow modes, missing `files` permission and reachable use in freestanding
  code. Verify effect reports and guest allocation counts.
- Check formatting, focused metadata, permission/effect and Wasm import
  regressions. Confirm no new import, instruction count or runtime dependency
  when the query is unused, including a files-using workload. Add a deterministic
  classification workload with instruction counts. Record actual per-backend
  platform results without expanding skip inventories.
- Coordinate hard-link alias, unknown identity and ordering regressions with
  the independent-read dispatch implementation.

Review must settle the enum versus record API, unavailable-classification rule,
and reuse of `ReadFailed` before coding. Platform mappings and descriptor identity
require their own implementation evidence.
