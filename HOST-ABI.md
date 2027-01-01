# Core Wasm host contract

Both Clang and Direct Wasm use these synchronous `env` imports. This is a private
core-Wasm integration contract, not WASI or the Component Model canonical ABI.
Guest `usize` values remain 64-bit; host buffer pointers and lengths below are
unsigned wasm32 offsets/counts carried in i32 values.

## Argument checks

`native_call` and `runtime/js/wasm-call.mjs` validate integer arguments before loading or
invoking the module: decimal strings must denote values in the declared integer
range, and booleans must be 0 or 1. The Python adapter also rejects fractional
numeric inputs instead of silently truncating them. The Wasm adapter uses BigInt
for all range checks before converting 32-bit values to Number; unsigned 64-bit
values retain their bits across the signed core-Wasm transport. Float conversion
behavior is unchanged. Raw C/core-Wasm embeddings must enforce these preconditions
themselves; the low-level instance facade does not have manifest type information.

| Import | Core signature | Meaning |
|---|---|---|
| `write` | `(i32 pointer, i32 length) -> void` | Append UTF-8 diagnostic or print text, preserving NULs and an initial BOM. |
| `integer` | `(i64 value, i32 unsigned) -> void` | Append signed or unsigned decimal text. |
| `number` | `(f64 value, i32 precision) -> void` | Append the shortest text that reads back to the same f32 or f64, laid out as `core/format_float` writes it (`0.1`, `100.0`, `1e+16`, `-0.0`, `inf`, `nan`); precision is 32 or 64. Modules from `crank build` format floats themselves and do not import it; Direct Wasm modules built by other drivers still do. |
| `read` | `(i32 pointer, i32 capacity) -> i32` | Fill at most capacity bytes; return a count, zero for EOF, or a negative status for failure. |
| `random_fill` | `(i32 pointer, i32 length) -> i32` | Fill all requested bytes from the host random source; 0 for success, -2 for unavailable, -5 for denial, -1 for other failure. Maximum length 65,536. |
| `write_bytes` | `(i32 pointer, i32 length) -> i32` | Write all supplied bytes; return zero for success or nonzero for failure. |
| `write_error` | `(i32 pointer, i32 length) -> i32` | As `write_bytes`, for standard error. Imported only by `core.io.write_stream` on the `stderr` Stream. |
| `path_open` | `(i32 path, i32 length, i32 directory) -> i32` | Open what the raw-byte path of the host names, links followed, as a directory (directory 1) or as a file for reading (directory 0). Return a non-negative handle or a status (below). A directory must not open as a file: -7. |
| `file_read` | `(i32 handle, i32 pointer, i32 capacity) -> i32` | As `read`, from an open file. |
| `file_read_at` | `(i32 handle, i32 pointer, i32 capacity, i64 position) -> i32` | As `file_read`, from that byte of the file on, as POSIX `pread` does: the place where `file_read` goes on does not move. |
| `file_write` | `(i32 handle, i32 pointer, i32 length) -> i32` | As `write_bytes`, to an open file. |
| `file_close` | `(i32 handle) -> i32` | Close the handle; zero for success, nonzero for failure. |
| `file_sync` | `(i32 handle) -> i32` | Wait until the contents of an open file, or the names in an open directory, are on the disk; zero for success, -13 when the host cannot do that for a directory, another value for failure. |
| `file_size` | `(i32 handle) -> i64` | The size in bytes of an open file, or -1 for failure. |
| `file_modified_ns` | `(i32 handle, i32 out, i32 capacity) -> i32` | Write eight little-endian bytes of signed Unix nanoseconds on success (0). Return -1 on failure or short storage, -2 for unavailable, nonregular or out of range, -5 for denial. Leave output untouched on error. |
| `file_kind` | `(i32 handle) -> i32` | Classify the held object: 0 for regular, 1 for another known type, -1 for failure, -2 for unavailable or unknown type, -5 for permission denial. |
| `file_truncate` | `(i32 handle, i64 size) -> i32` | Cut an open file to size bytes, or grow it with zero bytes, as POSIX `ftruncate` does; the place where `file_read` and `file_write` go on does not move. Zero for success, -1 for failure, also for a size of 2^63 or more. |
| `dir_open` | `(i32 handle, i32 path, i32 length, i32 directory) -> i32` | Open the path beneath an open directory, as a directory (directory 1) or as a file for reading (directory 0). Handle -1 is the working directory here and in the four calls below. An empty path opens the directory itself, as a handle of its own. Return a non-negative handle or a status (below); -2 when the host has no directory support. |
| `dir_create` | `(i32 handle, i32 path, i32 length, i32 how) -> i32` | Open a file beneath an open directory for writing. How 0 creates it or empties the one that is there. How 1 only creates and fails with -6 if the path names anything. How 2 creates it or keeps what is there, and every write goes to its end. How 512 plus nine permission bits only creates too and gives the file exactly those bits, whatever the umask, and never more on the way there; a host without permission bits ignores them. Return a non-negative handle or a status. |
| `dir_mode` | `(i32 handle, i32 path, i32 length) -> i32` | The nine permission bits of the regular file at the path beneath an open directory, 0 from a host that has none, or a status: -3 for a link, -7 for a directory, -9 for anything else that is not a regular file. |
| `dir_change` | `(i32 handle, i32 path, i32 length, i32 change) -> i32` | Make a directory (change 0), delete a file or link (1) or delete an empty directory (2) beneath an open directory. Return zero or a status. |
| `dir_rename` | `(i32 handle, i32 from, i32 from_length, i32 to, i32 to_length) -> i32` | Rename beneath an open directory, over an existing file or empty directory, as POSIX `rename` does. Return zero or a status. |
| `dir_list` | `(i32 handle, i32 pointer, i32 capacity) -> i32` | List an open directory without `.` and `..`. Each entry contains a kind byte (`f` file, `d` directory, `l` symbolic link, `o` other), the raw name and a NUL. Entries may appear in any order. Return the full length or a negative status and copy at most capacity bytes. Return -2 when directory listing is unavailable. |

For `random_fill`, the pointer and length are unsigned Wasm offsets and counts.
A request beyond current memory or over 65,536 bytes is a contract violation.
A valid zero-length request succeeds without contacting the provider. On failure
the contents of the requested range are unspecified; other bytes remain
unchanged. Unexpected nonzero statuses map to `random.Error.Failed`.

Statuses, shared by `path_open` and the `dir_*` calls. `core.fs` turns each into
the `fs.Error` variant, so hosts must agree on them:

| Status | POSIX cause | `fs.Error` |
|---|---|---|
| -1, and any status not listed | any other | `OpenFailed`, `ReadFailed`, `CreateFailed`, `RenameFailed` or `DeleteFailed`, by the call |
| -2 | no file system or directory support | `Unavailable` |
| -3 | `ELOOP`, or a symbolic link in the path of a `dir_*` call | `SymbolicLink` |
| -4 | `ENOENT` | `NotFound` |
| -5 | `EACCES`, `EPERM`, `EROFS` | `PermissionDenied` |
| -6 | `EEXIST` | `AlreadyExists` |
| -7 | `EISDIR`, or a directory opened as a file | `IsDirectory` |
| -8 | `ENOTDIR` | `NotDirectory` |
| -9 | `ENXIO`, or not a regular file in `dir_open`, `dir_create` and `dir_mode` | `NotRegularFile` |
| -10 | `ENAMETOOLONG`, a NUL byte, a name a `dir_*` call refuses | `InvalidPath` |
| -11 | `ENOTEMPTY` | `NotEmpty` |
| -12 | none; a `--wasi` module alone: the path is in no directory that the host gave | `NotGranted` |
| -13 | none; `file_sync` of a directory alone: the host cannot | `SyncUnsupported` |

A host may answer -1 for every failure; its programs then see the last variant of
the first row.

The `dir_*` imports exist only in modules that call `core.dir`. The guest sends
paths `core.path` has parsed, but a host must not rely on that: it opens the
names one at a time, each relative to the one before, follows no symbolic link
and refuses an empty name, `.`, `..` and NUL. `dir_change` and `dir_rename` open the
directories that hold the last names in that way and act on the last name itself, also
when it is a link. As a file it opens only a regular
file and never blocks on a FIFO: POSIX hosts open with `O_NONBLOCK`, then check
the type. `file_read`, `file_read_at`, `file_write`, `file_sync`, `file_modified_ns`, `file_size`, `file_kind`, `file_truncate` and `file_close` take
the handles `dir_open` and `dir_create` return. `file_close` of -1 fails and changes nothing.
The Windows native runtime uses handle-relative NT lookups, rejects trailing
dots and spaces in path components, and classifies reparse points as links.
Directory sync returns -13. Renaming over an existing directory can fail on
Windows even when it is empty.
`file_kind` inspects the open descriptor without looking up its former name. It
works on read-only and write-only handles, leaves the sequential position and
contents alone, and fails for invalid or closed handles, including -1. Only a
positive identification of a regular file returns 0. `core.fs.kind` maps -2 to
`Unavailable`, -5 to `PermissionDenied`, and all other failures or unrecognized
signed i32 statuses to `ReadFailed`.

The [kernel writer lock](docs/reference/file-lock.md#kernel-lock) adds no
Wasm import. Both Wasm backends return the unsupported result locally
for a writable grant. Hosts need no lock callback. The marker protocol
continues to use ordinary directory operations.

The native and interpreter operation `host_dir_lock` borrows a directory
handle and a relative byte path. A nonnegative result transfers an open
locked file handle for consuming close. The lock operation returns -14
for contention and -15 for an unsupported lock. Other negative statuses
follow directory errors. These two private statuses do not change the
Wasm status table.

Native programs never get a file on descriptors 0 to 2: one that starts with a standard
stream closed would print into it.

The optional `core:fs` operations `writeback` and `sync_data` add no Wasm
imports. Both Wasm emitters, including WASI, return the internal unsupported
status (-13) after the library checks the write right and range. For these
two operations the library returns `false`. Directory `file_sync` continues
to map -13 to `SyncUnsupported`. Neither operation issues `file_sync` or
`fd_sync` as a substitute.

The `file_*` imports exist only in modules that call `core.fs`, each only when
the program reaches the function that uses it. The handle is the one a
`core.host.FileAccess` token carries (SPEC.md, "File handles"): `core.fs.read` is one
`file_read` of at most 2^30 bytes, `write` one `file_write` of all its bytes and
`close` one `file_close`. Native builds use POSIX or Windows CRT file descriptors.
The Windows native, interpreter and Node adapters require UTF-8 for
`path_open`. They preserve a leading U+FEFF and reject malformed sequences
with `InvalidPath`. The native adapter uses
[MultiByteToWideChar](https://learn.microsoft.com/en-us/windows/win32/api/stringapiset/nf-stringapiset-multibytetowidechar)
with strict UTF-8 validation and the
[wide CRT open](https://learn.microsoft.com/en-us/cpp/c-runtime-library/reference/sopen-s-wsopen-s?view=msvc-170)
so the current Windows code page cannot change which file opens.

For `read_at`, POSIX uses `pread`. On Windows the interpreter and native
runtime use [ReOpenFile](https://learn.microsoft.com/en-us/windows/win32/api/winbase/nf-winbase-reopenfile)
on the held disk object for a temporary read-only handle with its own cursor.
Only this handle is positioned and closed. A non-disk handle, a sharing or
access refusal, or an offset outside the signed 64-bit range fails with
`ReadFailed`. No path lookup or seek on the caller's handle is attempted.

| `args` | `(i32 pointer, i32 capacity) -> i32` | Program arguments after the program name, each followed by NUL; return the full length (negative for failure) and copy at most capacity bytes. |
| `env` | `(i32 name, i32 name_length, i32 pointer, i32 capacity) -> i32` | Value of the named environment variable; return its full length, -1 when unset, -2 for failure, and copy at most capacity bytes. |

`os.args(host, mut alloc)` and `os.env(host, mut alloc, name)` take the `Host`
capability of `main` and an explicit allocator (`SystemAllocator`, `Arena` or a
borrowed `Allocator`), and return `host.Error!Buffer(u8)` owned by that allocator. The
`Host` argument is checked and erased; it has no run-time representation.
`io.read_all(mut alloc)` likewise reads into the caller's allocator, and the
`read_host_file` intrinsic is gone: use `dir.read_file` or `fs.read_path`. The guest asks for the
length with capacity zero, allocates exactly that many bytes and fills them with a
second call; when the length changes between the calls the block is released and
the guest asks again, and a length still changing after three attempts is `host query failed`. Under `--wasi` the guest
instead sizes the WASI string vector, takes one block of exactly that size from the
caller's allocator and compacts the payload into it. An unset
variable is `environment variable not set`. Programs that do not call them import
neither function and their artifacts are unchanged. `bytes.until(arguments, 0, start)`
of `core:bytes` gives the argument that begins at `start`. JavaScript hosts supply
`io.args` (strings) and `io.env` (an object). Native POSIX builds read
`argv` and `environ`. On the Windows MSVC ABI, the executable reads the
wide arguments and environment supplied to `wmain`, encoding them as UTF-8
without using the active ANSI code page. Environment names match exact
bytes up to the first equals sign. Invalid UTF-16 in an argument or in
the selected value yields `host query failed`.
`crank run` hands on the words after `--` on every backend, and the
interpreter sees its process environment.

`write_bytes` does not return a partial-write count. Adapters backed by partial-write
APIs must complete the write or report failure. Binary output must not pass through
a UTF-8 decoder before delivery. Formatted output and byte output preserve their
program order. `print` retains its existing capability-free diagnostic behavior;
`io.read_all` and `io.write_all` require the language's `IO` context.

## Network channel

Both hosted Wasm backends use synchronous `env` imports for
[`core:net`](docs/reference/net.md). The host supplies one channel per
instance and retains control of any sockets. An instance without a grant gets
`net.Error.ConnectionNotGranted`. The library needs the `network` permission when a
permissions table is present. Freestanding Wasm and component builds
reject the import with E209. WASI Preview 1 uses the separate
[WASI socket](#wasi-socket) adapter when explicitly enabled.

| Import | Core signature | Result |
| --- | --- | --- |
| `net_take` | `() -> i32` | `-1` for no grant, 0 for a preconnected stream, 1 for a single endpoint or resolver request, 2 for an ordered batch, 3 for a [UDP channel](docs/reference/udp.md) |
| `net_read` | `(i32 pointer, i32 capacity) -> i32` | Bytes read, zero at EOF or `-1` on failure |
| `net_write` | `(i32 pointer, i32 length) -> i32` | Bytes accepted by the channel or `-1` on failure |
| `net_read_cancel` | `(i32 pointer, i32 capacity, i64 cancel) -> i32` | As for `net_read`, plus `-2` on deadline expiry |
| `net_write_cancel` | `(i32 pointer, i32 length, i64 cancel) -> i32` | As for `net_write`, plus `-2` on deadline expiry |
| `net_close` | `(i32 handle) -> i32` | Consume handle 1 and return 0 on success or `-1` on failure |

One claim attempt consumes the grant, including a failed attempt.
A valid mode that differs from the guest request causes the guest to
close the channel and report `ConnectionNotGranted`. Modes 1 and 2 use the
[launcher protocol](core/net.crk) for endpoint negotiation. The host
must validate the requested direction and exact numeric endpoints before
opening a socket. Only mode 0 starts with application bytes.

The dedicated [resolver](docs/reference/dns.md) also uses mode 1.
Operation 3 selects a 256-byte lookup request in place of a TCP request.
The resolver checks the exact granted name and family before lookup.
A TCP host must reject operation 3. A resolver must reject dial and
accept requests. Neither host may switch operations on a failed request.
Mode 3 uses a separate [datagram protocol](docs/reference/udp.md).
A zero-length datagram still transfers a frame over the channel.

In Node worker mode, all instances in one invocation share the claim.
The launcher supplies only a mode 0 channel. Workers use synchronous
nonblocking pipe operations with one active transfer per direction.
The guest may close the channel once the operations finish. Runner
cleanup releases an unclosed channel after the workers have stopped.

A single read or write transfers at most 65,536 bytes. Counts can be
short. A nonempty write returning zero fails with `ConnectionWriteFailed`.
The guest skips empty transfers. Batch payloads are limited to 65,535
bytes per command by their separate two-byte length field.

The last argument of each cancellable operation is the raw `task.Cancel`
token from [the specification](SPEC.md). The guest checks it before
every nonempty transfer. A running token (0) or an even test-clock token
at least 4 uses ordinary I/O. For an odd token at least 5, the absolute
deadline in monotonic nanoseconds is `(cancel >> 1) - 2`. The host must
bound the wait and leave no pending operation on return. A transfer
that already made progress reports its count. A host without bounded
waits returns `-1` for a live deadline.

### JavaScript provider

Set `options.network` to an explicit provider and pass the options as
the third argument of [`instantiate(bytes, write, options)`](runtime/js/wasm-runtime.mjs).
The provider implements synchronous `take()`, `read(bytes)`,
`write(bytes)` and `close(handle)` callbacks with the return values
above. All four must be present for a grant. Supply a separate provider
for each instance. Without an explicit provider, ordinary standard
stream callbacks supply no network authority.

Live deadlines use additional synchronous `readUntil(bytes, until)` and
`writeUntil(bytes, until)` callbacks. The absolute deadline `until` is a
BigInt in the same clock domain as `monotonic_ns()`. Missing callbacks
fail that operation. On POSIX and Windows, `crank-stream --network --clock`
provides both callbacks using nonblocking private pipes.

The adapter validates the guest range and passes a temporary
`Uint8Array` to each transfer callback. A read fills the array and
returns the number of initialized bytes. Only that prefix reaches the
guest. A write receives a copy of the input. Return a signed integer
status. Out-of-range counts, promises and changes to guest memory size
during a transfer violate the contract. The adapter releases its claim
before invoking `close`, even if that callback fails. Closing an invalid
handle returns `-1` and leaves the live claim unchanged. The embedding host
must also release its resources when an instance traps or is abandoned.

## C exports

`export extern "C" fn name` is exported as `name`, with the same signature from
both Wasm backends:

| Crank | Core signature |
|---|---|
| `i8` to `u32`, `bool` | i32, in the range of the type |
| `i64`, `u64`, `usize` | i64 |
| `f32`, `f64` | the same |
| `[]T`, `mut []T` | i32 address, i32 count of elements |
| an `extern "C" type` parameter | i32 address; the guest copies the record |
| an `extern "C" type` result | a leading i32 address that the guest fills; no result |
| an `E!T` result | i32 code, 0 for success; a trailing i32 address that receives the `T` on success; none for `E!void` |

For each such error enum the module also exports `LIBRARY_E_message: (i32 code) -> i32`,
the address of the NUL-terminated UTF-8 message in static data. SPEC.md, "C
exports", has the codes and says what LIBRARY is.

Elements and records have their C layout, little-endian, with `usize` 8 bytes
wide. This differs from clang's wasm32 `size_t`, so a guest written in C must
declare `uint64_t` there. A null address for a nonempty slice or for a record
traps (R012), except in a `--no-trap` build, which does not check. Other addresses, their alignment and the ranges of small integers
are the host's responsibility.

A hosted module with such an address in a signature also exports

    crank_alloc: (i32 size) -> i32
    crank_free: (i32 address) -> void

`crank_alloc` returns 16-byte aligned memory, or 0 when there is none or the size
is 0. The host writes arguments there and frees the block after the call, when it
likes. It must not grow the memory itself: the guest allocator would use the same
pages. Growth inside a call detaches JavaScript views, so make them again after
each call. A freestanding module has no allocator and exports neither function:
there the host grows the memory and owns the new pages.

```js
const at = exports.crank_alloc(bytes.length);
new Uint8Array(exports.memory.buffer, at, bytes.length).set(bytes);
const sum = exports.checksum(at, bytes.length) >>> 0;
exports.crank_free(at);
```

Calls follow the no-reentry rule below. `module.json` lists these exports with
`"c_export": true`. `module.h` describes the native library only.

A Wasm instance is for one thread. Any number of threads may call a native library
at once; memory that one call can write must not be passed to another call that runs
at the same time.

### Scoped native worker teams

A C11 host on POSIX or Windows may opt into [crank_team.h](runtime/c/crank_team.h) for
pure, terminating Crank exports of shape `fn(i32) -> E!i64`. Define
`CRANK_TEAM_IMPLEMENTATION` in one host translation unit. The POSIX
adapter uses pthreads. The Windows adapter uses the CRT's
`_beginthreadex`, an SRW lock and condition variables. The owner calls
`crank_team_scope` with one to eight participants, submits up to 64 copied
inputs per batch and receives ordered values, errors or cancellations.
Only unclaimed jobs can be cancelled. A normal return drains outstanding
work and releases every worker. [The owner contract and example](tools/checks/native_team/README.md)
cover explicit joins, early shutdown and serial fallback. Existing native
libraries require no changes and retain the same no-reentry rule.

## Component exports

`crank build --target wasm --component` is a build mode of the same
`export extern "C" fn`; there is no other syntax. Both Wasm backends then export
the entry points of the component model's canonical ABI instead of the ones
of "C exports", never both, and write two files beside `module.wasm`:
`module.wit`, the exports as one world, `package crank:LIBRARY; world LIBRARY { ... }`,
and `module.component.wasm`, a component that instantiates the core module and
lifts each export under the names of `module.wit`. Both files and the entry
points come from one description of the exports, and both backends write the
same `module.wit`.

A hosted component may use the monotonic clock through a leading `Host`
parameter. The component links the core import `env.monotonic_ns` to
`wasi:clocks/monotonic-clock@0.2.3`'s `now`. An instant beyond the signed
64-bit domain traps. For `env.sleep_ns`, the component also imports
`wasi:io/poll@0.2.3`. Each positive duration acquires a timer with
`subscribe-duration`, borrows it for `pollable.block` and drops it before
returning. Other core imports are rejected. The host supplies the named
interfaces when it instantiates the component.

| Crank | WIT | Core values |
|---|---|---|
| `i8` to `u32`, `bool` | `s8` to `u32`, `bool` | i32 |
| `i64`, `u64`, `usize` | `s64`, `u64`, `u64` | i64 |
| `f32`, `f64` | the same | the same |
| `[]T` | `list<T>` | i32 address, i32 count |
| an `extern "C" type` with fields | `record` | its fields, one after another |
| an error enum | `enum` | i32 case |
| `E!T`, `E!void` | `result<T, E>`, `result<_, E>` | see below |

Names are in kebab-case: `parse_number` is `parse-number`, `ParseError` is
`parse-error`, `too_long` is `too-long`.

- A result of more than one core value is written to memory of the guest and
  its i32 address is the result. This holds for a record of more than one
  number and for every `E!T`, also `E!void`: the case of the result and the
  case of the enum are two values. The storage holds until the next call.
- In a result the case is 0 for the value and 1 for the error, in one byte.
  The case of the enum is the code of "C exports" minus 1.
- A record and an enum are exported by the component as types of their own
  name, and the functions refer to those exports.
- A module with a list in a signature exports
  `cabi_realloc: (i32 old, i32 old_size, i32 alignment, i32 size) -> i32` on the
  allocator behind `crank_alloc`, so `--memory-limit` bounds it. The host asks
  for the address of an empty list too; the answer is then the alignment, and
  nothing frees it. `crank_alloc` and `crank_free` are not exported.
- The entry point frees each list after the call, which keeps the argument
  borrowed for the call as in "C exports".
- There are no R012 checks: a component host passes no address but the one
  that `cabi_realloc` returned, which traps instead of returning null.

**E217**, reported only with `--component` and before anything is written,
refuses what WIT cannot state: a `mut []T` parameter, an opaque type, a pointer
or array field, a name with no kebab-case form or two names with the same one,
more than 16 values in the parameters once records are spread out, and a list
under `--profile freestanding`, which has no allocator. `--wasi` has no
component form yet. The `LIBRARY_E_message` functions stay core exports only.

## JavaScript integration

`instantiate(bytes, write, io)` in `runtime/js/wasm-runtime.mjs` accepts a text callback and
optional `io.read(view)` / `io.write(view)` / `io.error(view)` /
`io.randomFill(view)` callbacks and an
`io.files` object (`openPath(pathBytes, directory)`, `read(handle, view)`, `readAt(handle, view, position)` with a BigInt, `write(handle, view)`,
`sync(handle)`, `close(handle)`, optional `modifiedNs(handle)` returning `{status: 0, nanos: bigint}` or `{status: negativeCode}` (missing callback returns -2), optional `kind(handle)` returning the `file_kind` status (missing callback returns -2), and for `core.dir` `openBeneath(handle, pathBytes, directory)`,
`list(handle)`, `create(handle, pathBytes, how)`, `mode(handle, pathBytes)`, `change(handle, pathBytes, change)` and
`rename(handle, fromBytes, toBytes)`). A missing directory callback reports `Unavailable`.
`list(handle)` returns the listing bytes, null for a generic failure, or a negative status (-2 when unavailable).
Without `io.files`,
as in the browser worker (`runtime/js/wasm-worker.mjs`), `path_open` returns -2 and every
`core.fs` call fails with `fs.Error.Unavailable` (`the host gives the program no file access`). It returns an instance facade
whose exports guard against synchronous same-instance reentry. Every entry releases
the guard in `finally`, including after traps and host exceptions. Custom hosts
that instantiate modules themselves must enforce the same no-reentry rule: public
entry wrappers reset the guest shadow stack and are not nested-entry points.

I/O callbacks receive borrowed `Uint8Array` views. Read callbacks fill the view;
write callbacks read it. Callbacks must not retain these views, mutate unrelated
guest memory, or grow guest memory. Copy bytes to retain them. The adapter creates
a fresh view on each call because guest memory growth can invalidate old views.
Callbacks must complete synchronously; Promise results are rejected. I/O statuses
must be signed i32 integers, and read counts exceeding capacity are rejected.

The random callback fills the entire view synchronously and returns a status
from the `random_fill` contract. The host must provide a real random source.
An absent callback gives -2 (`random.Error.RandomUnavailable`).

Missing read/write-byte callbacks return a failure status, producing `input read
failed` or `output write failed` language errors. A malformed callback result,
thrown host exception, or reentry attempt aborts execution instead. Guest cleanup
does not run on these aborts; discard the instance if abandoned heap allocations
must be reclaimed. The adapter is a host programming contract, not isolation from
an embedding application that already has access to guest memory.

### Node directory support on macOS and Windows

The Node adapter in `runtime/js/wasm-node-files.mjs` walks Linux directories via
`/proc/self/fd`. On macOS, enable descriptor-relative operations by building
the Node-API addon from the repository root with Apple Clang and a Node
installation that includes its headers. Run the following in the same shell
as the Crank commands that need directory access.

```sh
addon_dir="$(mktemp -d)"
node_include="$(dirname "$(node -p process.execPath)")/../include/node"
/usr/bin/clang -O2 -bundle -undefined dynamic_lookup -I"$node_include" \
  runtime/js/wasm-node-dir.c -o "$addon_dir/crank-node-dir.node"
export CRANK_NODE_DIR_ADDON="$addon_dir/crank-node-dir.node"
```

The absolute `.node` path selects native code loaded into the host. Use a
trusted build in a private directory. Unset `CRANK_NODE_DIR_ADDON` before
removing the build. The runtime never invokes a compiler. An invalid configured
addon fails to load. The addon shares the native backend's `openat` walk,
no-follow checks and directory listings. It keeps the original descriptor
even if a directory is moved.

Windows hosted Wasm workers use the same opt-in addon. Build with the Node
headers and the Windows `node.lib` for the installed Node version and
architecture, using a Visual Studio developer shell. For example, with
`$nodeInclude` and `$nodeLib` pointing to the SDK's include directory and
import library:

```powershell
$addon = Join-Path $env:TEMP 'crank-node-dir.node'
clang -fuse-ld=lld -fms-runtime-lib=dll -shared -O2 "-I$nodeInclude" runtime/js/wasm-node-dir.c $nodeLib -lkernel32 -o $addon
$env:CRANK_NODE_DIR_ADDON = $addon
```

The Windows bridge uses the native handle-relative directory walk. It
rejects junctions and other reparse points inside the grant, and verifies
complete held file identities for worker dispatch. Directory sync returns
`SyncUnsupported`. The held directory may prevent rename or deletion until
the Wasm invocation releases it.

With no addon configured, macOS supports single file names under the
working-directory grant (`-1`) for opens, creation and unlink. It uses
a no-follow open or acts on the name itself. No other directory handle falls
back to the working directory.

## Trap reports

A failed check traps with `unreachable`, which says neither what failed nor
where. A hosted module built without `--release` therefore also exports

    trap_report: () -> i32

which returns the address of a NUL-terminated UTF-8 line in `memory`, or 0. The
line is `file:line:col: error[CODE]: message` and a newline, with the code and
position the interpreter gives the same fault, cut at 999 bytes. Call it after a
trap; it returns each line once. Nothing is imported, so a host that ignores the
export runs the module as before and sees a plain `unreachable`. The export is
not in `module.json`. `trap_report` is refused as the name of a C export, so the
names cannot meet.

A `--release` module names no failed check, also when it has C exports; only native
libraries report there (SPEC.md, "C exports"). A hosted `--release` module with a
stack in `memory` still exports `trap_report`, for the one line below. In a Clang
module the C stack is at the bottom of `memory`, so a stack that runs out traps
instead of writing over the data, and the host can tell that trap from any other.

An exhausted stack is the trap R011, `error[R011]: Stack overflow`. For the C or
Direct Wasm stack in linear memory, `trap_report` returns that line; a Direct
Wasm module puts the position of the function that overflowed in front, as a
native debug build does, and a Clang module gives no position. The engine's own
call stack has no check in the module: the host maps the engine's error
(`RangeError` in V8, `TrapCode.STACK_OVERFLOW` in Wasmtime) to R011, and places
it with "Debug data" below when the module has it.

`instantiate` in `runtime/js/wasm-runtime.mjs` does both. A call into the module throws a
`WebAssembly.RuntimeError` whose `message` and `trapReport` are the line without
its newline; a trap with no report keeps the engine's message and has no
`trapReport`. A `--wasi` module also writes the line to file descriptor 2 before
it traps, so any WASI host shows it.
For an exhausted stack a Clang module does this in a debug build only, since it takes a check in
each function; after a release build the host asks `trap_report`.

Both backends reserve a stack of 64 KiB in `memory`. A debug Clang module keeps
every temporary of a function in its frame, so its frames are about seven times
as large as those of Direct Wasm. A hosted one in which a function of more than a
few lines calls itself, directly or through others, therefore has a stack of 512
KiB, and starts with 7 more pages. The recursion in `core:sort` and
`core:sort_by` is shallow and does not count. A `--release` module, one with `--memory-limit`
or `--wasm-memory-pages` and a freestanding one keep 64 KiB. `stack_size` in
`build.json` states it.

Freestanding modules and `--no-trap` builds have neither the export nor any source
path; a release module has no source path, and the export only for its stack. `--wasm-backend direct` accepts `--release` for this:
it selects no other optimization. A driver that calls `direct_wasm.build` gets
the reports of a debug module only with `trap_reports=True`.

## Debug data

A hosted Direct Wasm module built without `--release` has the custom sections
`name` and `crank.places` after its data section, and `crank.lines` as well
when it is built with `--line-table` (`build(line_table=True)`): the line
table is opt-in, since it makes emission slower. None of them changes what
the module does, and a host may ignore them.

- `name`, the standard name section: the source name of each function of the
  program (subsection 1) and of each parameter (subsection 2). Engines and
  tools show these in place of `wasm-function[n]`. Other locals have no name:
  the emitter reuses and merges them.
- `crank.places`: a vector of `(function index, text)` in index order, the
  index and the length of the text as unsigned LEB128, the text
  `file:line:col` of the function's declaration in UTF-8. Functions the
  compiler adds have no entry.

- `crank.lines`, with `--line-table` or `--dwarf`: a vector of file names, then a vector of
  `(offset step, file, line)`, all unsigned LEB128. An entry is the first
  instruction of a statement; its offset in the module is the sum of the steps
  up to it, `file` is one more than the index of its file, and `line` its
  line. The start of every function body is an entry with file 0, which has no
  line. The line of an offset is that of the last entry at or before it.

For a debugger, build with
`./crank build main.crk --target wasm --wasm-backend direct --dwarf -o out`.
This implies `--line-table` and adds DWARF 4 line and function information
and locations for eligible parameters and locals.
By-value numeric and boolean parameters carry their Crank types when
the Wasm slot matches. Narrow integers and booleans retain their source
byte sizes in an i32 slot. For a numeric or boolean `ref` parameter
or a memory-backed `mut` parameter, the debugger reads linear memory at
the address held in the wasm32 parameter slot. For a cached `mut`
parameter, it reads the Wasm local after the initial load. Between a call's
flush and reload it reads the caller's memory. This also covers a lend in
the arguments of an indirect call and a lend to a callee expanded in place.
For an unverified lend inside a loop, the location ends before the outermost
enclosing loop. A parameter location also ends at the first possible overwrite
of its ABI slot.

For a `ref` or `mut` record parameter the debugger reads the caller's
storage. A by-value parameter can expose its snapshot when the callee
reads it directly at the incoming address. Both follow the same ABI slot
lifetime rule. Nonempty records can nest other records, numeric and boolean
fields, nonempty fixed arrays, tagged enums and supported view descriptors. The debugger
uses each field's wasm32 offset and byte size, including padding from `align(N)`. A view
descriptor exposes a typed wasm32 `data` pointer and a `usize` length
(`len`). If any field lacks a complete type, the parameter retains its raw
Wasm location.

For ordinary tagged enums, the debugger can read the four-byte `tag`
as a variant name. DWARF variant entries describe each positional payload
at its wasm32 offset only for the matching tag. Empty variants and tag
zero have no payload entry. The same location rules apply as for records,
including the restrictions on views in locals. Niche enums, error enums
and enums with any unsupported payload keep the fallback behavior.

A scalar declared inside a nested `if`, `else` or `while` becomes visible
after initialization and leaves scope at the arm or loop boundary. The
next loop condition cannot see the previous iteration's local. A mutable
outer variable stays visible across assignments in inner scopes when every
store matches its expected control path in the emitted code. The debugger
reads its current value directly from its dedicated slot.
For integer ranges, the index is visible after the loop guard succeeds
and before the step writes the next index. A `continue` leaves the body
before the step. Match arms expose scalar locals and positional payloads
when the emitted branch bounds their lifetime.

For an address-taken numeric or boolean local, an eligible record or a
nonempty fixed array of supported elements without views,
the debugger reads linear memory at the Wasm frame pointer plus the slot's
byte offset. This includes updates through a mutable borrow. The location
starts after the debugger can verify initialization in the declaring scope.
For an address-taken mutable scalar, this includes a store after an inlined
initializer. The location ends at the scope boundary or first possible
stack restore, whichever comes first. A frame taken and restored by an inlined callee leaves the
caller's frame locations active. Line-table builds retain frames that hold
address-taken mutable scalars. A return in an earlier arm can restore
the stack without hiding declarations in a later arm.
On a loop backedge, the local remains hidden until the next iteration
initializes it.

A scoped mutable alias of a stable place or an immutable record bound to
a shared element can expose the captured address after its single verified
pointer assignment. This includes mutable element aliases of a slice
parameter used only for indexing and length queries. Rebinding the
descriptor disqualifies those aliases because the new backing storage
may expire earlier. Writes through the alias update the displayed value.
The location ends at the enclosing scope boundary or first possible stack
restore. Local records and aliases containing views, aliases into resizable
buffers, ambiguous initializers and declarations without a surviving scope
can be omitted.

An expanded call can appear as an inline frame. Its DWARF records the
callee's declaration, the caller's file, line and call column, and
any nested expansions. Parameters with verified Wasm slots, forwarded
constants, or stable borrowed addresses are visible in that frame.
Cached mutable parameters become visible after their initial load and
follow a tracked lend through memory and back. Numeric and boolean
locals with verified slots become visible after initialization. This
includes address-taken mutable scalars with a retained frame and
verified store. The debugger may omit other frame-backed locals, or an
expansion whose address range cannot be assigned to one lexical scope. A caller's memory-backed location can show the last value written
before the callee flushes its cache. The inline frame can show the live
cached value at the same breakpoint.

Source paths and names are visible in the output. Use
`llvm-dwarfdump --verify out/module.wasm` to validate the sections.
The option supports hosted debug core modules, including WASI, and rejects
components, release builds and `--no-trap`. A build receipt records
`wasm.dwarf` only when requested.

`instantiate` reads `crank.places` when the engine's stack runs out: R011 gets
the place of the innermost function on the engine's stack trace that has one.
It reads `crank.lines`, where the module has it, for a trap that has no report, such as a memory fault:
the engine names the offset of each frame (`wasm-function[n]:0x...`), and the
`message` becomes `file:line: ` and the engine's own message, with the line of
the innermost frame that has one. If no frame has a statement line,
the host falls back to the innermost available function declaration in
`crank.places`, prefixing the message with `file:line:col: `. Such a trap
still has no `trapReport` and no code.

Release, freestanding and `--no-trap` modules have none of the sections and no
source name. Clang Wasm modules have none.

## Input ownership and resource limits

A read of standard input to its end accumulates input in guest-owned storage, growing capacity from 4096
bytes up to the existing 64 MiB limit. It probes for EOF at the limit: exactly
64 MiB succeeds, additional input produces `allocation failed`. Read failures and
allocation failures release partial storage. Empty input returns an empty buffer
without a live allocation. Successful buffers follow ordinary move/destruction
rules; no host-owned language objects cross the boundary.

`core.io.read_stream` and `core.fs.read_file` read into the caller's allocator
(SPEC.md, "Reading into an allocator"). Into an arena the guest offers the
host the arena's whole free tail in one `read` or `file_read` call, so the
capacity argument can be as large as the arena; the host still returns at most
that many bytes and 0 at EOF.

The browser worker supplies preloaded UTF-8 input, accumulates output bytes up to
64 KiB, and decodes once for display. It returns `stdoutBytes` as well as display
text. The playground terminates execution after five seconds. These are playground
limits, not language-level memory quotas or async semantics.

## WASI preview 1 command modules

`crank build FILE --target wasm --wasi` (either `--wasm-backend`) emits a WASI
0.1 command module instead of a module for the private `env` host above. The
hosted intrinsics map onto `wasi_snapshot_preview1` with no copy: `print` and
a write to the `stdout` Stream call `fd_write(1, ...)` until every byte is accepted, a write to the
`stderr` Stream does the same on `fd_write(2, ...)`, a read of `stdin`
calls `fd_read(0, ...)`, and the exported `_start` calls `uni_run` and passes its
status to `proc_exit`. The module exports `memory`. A debug module writes trap
reports to `fd_write(2, ...)` ("Trap reports"). Builds without `--wasi` are
byte-identical to before.

| Code | Meaning |
| --- | --- |
| E213 | Retired: `--wasi --wasm-backend direct` now compiles `core/format_float` into a module that prints floats |
| E214 | `--wasi` without `--target wasm`, with `--profile freestanding`, or an invalid `--wasi-socket` or `--wasi-requests` combination |
| E215 | a `--wasi` module still imports a non-WASI function |
| E216 | `--wasi` without `main` |

`python3 scripts/check_wasi.py` builds every `examples/*.crk` natively and with
`--wasi` on both Wasm backends, runs each under Wasmtime (the pinned Python
package, else the `wasmtime` CLI, else Node's `node:wasi` through
`tools/wasi-run.mjs`) with the same stdin, and compares stdout and exit status.
`os.args` and `os.env` map onto `args_sizes_get`/`args_get` and
`environ_sizes_get`/`environ_get`, imported only when a program calls them; the
scratch copy of the host tables is released before the call returns.
`random_fill` maps onto `random_get`, imported only when a reachable fill
requires it. Both adapters map WASI preview 1 `SUCCESS` (0) to 0, `ACCES` (2),
`PERM` (63), and `NOTCAPABLE` (76) to -5, `NOSYS` (52) and `NOTSUP` (58)
to -2, and all other nonzero errno values to -1.

### WASI socket

`--target wasm --wasi --wasi-socket` enables one preconnected stream
on descriptor 3 in a hosted command. The embedder must authorize and
verify the TCP peer before instantiating the guest and keep the descriptor
bound to that connection until close. Preview 1 cannot verify the peer.

For a guest-initiated connection, build with `--target wasm --wasi --wasi-requests`.
The [Wasmtime host](tools/wasi_socket/README.md) provides a dedicated
control channel on descriptor 4. This protocol is specific to Crank.
Preview 1 supplies the descriptor operations. The embedder supplies
connection setup. Never attach a raw TCP connection to descriptor 4.

The guest sends the [mode 1 request](#network-channel) in a 39-byte frame.
The host checks the entire frame against one exact grant before dialing
or listening. It returns one status byte. On success the same descriptor
carries application bytes. The setup frame and status stay local. A failed
request consumes the grant. Each build uses just its designated descriptor
and never probes the other. Each socket mode is mutually exclusive and requires a separate descriptor
table from the WASI file adapter.

Both emitters use only `wasi_snapshot_preview1` imports. The first claim
attempt consumes the grant. `fd_fdstat_get` must succeed and report
`SOCKET_STREAM`, blocking mode and both `FD_READ` and `FD_WRITE` rights.
A failed check leaves the descriptor with the host. A successful claim
enables `sock_recv` and `sock_send` with one iovec of at most 65,536 bytes
and zero input flags. Short transfers are allowed. Nonzero receive flags,
errors and counts above the offered length fail the operation. Empty
transfers return zero locally. Close invalidates the connection before
calling `fd_close`, even if that call fails.

Live deadlines require the right to set descriptor flags and poll the
granted socket. The adapter temporarily adds `NONBLOCK` using
`fd_fdstat_set_flags` and restores the original flags before returning.
`poll_oneoff` waits on the corresponding socket event and an absolute
monotonic clock subscription in the same domain as `clock_time_get`.
If the transfer returns `AGAIN`, the adapter polls against the original
deadline again. The adapter returns expiry before initiating a transfer
when the deadline has passed and preserves any successful byte count.
The embedder must keep exclusive use of the socket during the guest call.
For a request grant, socket polling and changes to descriptor flags
become available after the guest consumes the successful setup status.
Request negotiation uses the separate setup timeout.

Build with `--wasi --wasi-batch` for an ordered request grant on descriptor
5. The guest claims mode 2 and uses the existing [batch protocol](#network-channel).
The embedder checks each complete command against the next exact grant, and
holds at most one open TCP stream. Replies stay within the command channel.
Each transfer carries up to 65,535 bytes. Denial, expiry or socket failure
ends the batch and closes its sockets. A single monotonic deadline bounds
all socket operations in the batch.

Build with `--wasi --wasi-grants` for two to eight simultaneous preconnected
streams. Slot `i` maps to descriptor `6 + i`. The host must bind each to a
distinct approved TCP connection. Each descriptor must report `SOCKET_STREAM`,
`NONBLOCK`, `FD_READ` and `FD_WRITE` and support polling. Claims and close
are per slot. A retired slot cannot be reclaimed. Transfers use one iovec
of at most 65,536 bytes and map `AGAIN` to `WouldBlock`. A readiness wait
submits one relative monotonic clock and up to sixteen read/write
subscriptions to `poll_oneoff`. Their userdata values are zero for the clock
and one bit per interest, bits 0–7 for reads and 8–15 for writes. A zero
timeout probes the requested sockets once. A host must return ready sockets
even when the relative timeout is zero for this probe.

### WASI files

Files (`runtime/c/c_wasi_files_runtime.h`, `crank_lang/backends/direct_wasm/wasi_files.py`)
are imported only by a module with file calls:

| Host call | WASI calls |
| --- | --- |
| the working directory | `fd_prestat_get` and `fd_prestat_dir_name` from descriptor 3 up: the first directory named `.` or `/` |
| the start of a `path_open` path | the same calls: the given directory with the longest name that starts the path |
| `path_open`, `dir_open`, `dir_create` | for each name of the path `path_filestat_get`, `path_open`, `path_filestat_get`, `fd_filestat_get`; `fd_close` for each directory on the way |
| `dir_change` | the same for the directory that holds the last name, then `path_create_directory`, `path_unlink_file` or `path_remove_directory` with that name |
| `dir_rename` | the same for both directories, then `path_rename` |
| `dir_mode` | the same for the directory that holds the last name, then `path_filestat_get` with that name |
| `file_read_at` | `fd_pread` |
| `file_read`, `file_write`, `file_close` | `fd_read`, `fd_write` until every byte is accepted, `fd_close` |
| `file_sync` | `fd_sync`; its `badf`, Wasmtime's answer for any directory, and its `perm`, the answer of `node:wasi` on Windows, are -13 |
| `file_size`, `file_truncate` | the size field of `fd_filestat_get`, `fd_filestat_set_size` |
| `file_modified_ns` | `fd_filestat_get` byte 48, regular files only, values above the signed maximum return -2 |
| `file_kind` | filetype field of `fd_filestat_get` (4 regular, 0 unknown) |
| `dir_list` | `fd_readdir` from the start into 4096 bytes, then 16 times as many while they fill; again from the start on `noent`, at most 16 times |

If `path_unlink_file` returns `perm`, the guest calls `path_filestat_get`
on the final name relative to the same parent without following links.
A directory yields `IsDirectory`. A failed lookup or any other type keeps
`PermissionDenied`. For `path_remove_directory` and `path_rename`, `exist`
means `NotEmpty`, as on POSIX hosts.

The guest refuses `..` and links itself, and a path that no given directory holds. `path_open` gets one name
and no `symlink_follow`, and what it opened must have the device and inode of the
name itself, because `node:wasi` follows a last link all the same. A missing file is
made with `creat` and `excl`, which follow no link, and a file that exists is opened
without `creat` and truncated (`fd_filestat_set_size`) only after that check. When
the name is made, removed or replaced in between, the module looks again, at most 16
times.
A descriptor asks for the rights it uses: in a program that reaches no `dir_create`,
`dir_change` or `dir_rename`, a directory can be opened, listed and looked at, never
changed, and a host may give it for reading only. A program that reaches
`file_read_at` also asks for `fd_seek` on what it reads. The directory of a file opened for writing also has `fd_seek` among its
inheriting rights, because `node:wasi` refuses the file without it.

`fd_readdir` of Wasmtime looks at every entry of the directory in each call, so one
call for all of them keeps a long listing from taking quadratic time. The larger
buffer comes from the allocator of the program and is released at the end; without
memory for it the listing goes on in more calls.

A host that returns `nosys` or `notsup` for `fd_readdir` yields
`Unavailable`. A refusal for lack of access or rights yields
`PermissionDenied`. [Node 24.11.1 on Windows](https://github.com/nodejs/node/blob/v24.11.1/deps/uvwasi/src/uvwasi.c#L18-L20)
disables this call. Use Wasmtime for WASI directory listings on Windows.
There `file_truncate` also fails for a file that `dir_create` opened with how 2: Node
gives such a file the right to append alone, and the module cannot open it again.
The hosted Node directory adapter operates independently of WASI.

Wasmtime resolves each name from the open directory, so nothing outside can be
reached even while another program changes the tree. `node:wasi` resolves a
directory descriptor by its path, so a directory replaced by a link between two
names can lead outside, also for a file that is made, written, renamed or deleted. Node documents that
its WASI is no sandbox; use Wasmtime where another program can write to the directory.

## Scope and future adapters

`using` passes a lexical context pointer; `IO` is a 16-byte record of two `Stream` fields, input and output (SPEC.md, Host capability tokens).
It does not select an arbitrary runtime, grant an unforgeable permission, or choose
an allocator. Authority comes from the embedding application's supplied imports.
Filesystem and network operations require separate host grants.

WASI, Component Model interfaces, suspension, task cancellation, resource handles,
and bounded allocator profiles require their own contracts and validation. They
can build on this boundary without changing ordinary business logic to manipulate
host pointers directly.