# Kernel writer locks and open-file experiments

Status: partly built.

- Built: linear locks on dedicated local files through [core/file_lock.crk](../../core/file_lock.crk)
  on Linux and macOS with the interpreter and native backends.
- Not built: public operations to lock existing guest handles, update files
  under lock, or acquire a kernel lock on Windows or Wasm.

## Public contract

[`core:file_lock`](../reference/file-lock.md) supports a persistent lock file
on Linux and macOS with the interpreter and native backends. Its earlier
marker protocol remains available. The protocols need separate names and
an explicit choice by all cooperating writers.

A marker gives ownership to the writer that created the name. A killed
writer leaves that name occupied. Timestamps cannot distinguish a slow
writer from a dead one. For applications that need automatic release,
`try_lock` instead ties ownership to an open file description. This changes
the recovery procedure. A fresh process attempts the same lock on the same
file. Only after success may it inspect and repair an interrupted update.
It never infers liveness from the file's existence, contents or age.

### Acquisition and release

1. Borrow the directory capability and parsed path. Check the write right
   before lookup. Use the ordinary directory walk that refuses links.
2. Open or create a dedicated file for writing without truncation. Set
   close-on-exec and nonblocking flags and verify that the opened file is
   regular. A failed operation can still leave a newly created file.
3. On a supported local filesystem request `flock(LOCK_EX | LOCK_NB)`.
   Retry interruption. Contention returns `LockBusy` immediately. An
   unsupported operation returns `LockUnsupported`. On failure close any
   candidate handle and preserve the original error. Never remove the name.
4. Only success produces a linear `Lock`. Its private `FileAccess` can
   neither be extracted by application code nor replaced with an ordinary
   file. `unlock` and `discard_lock` consume it by closing exactly once.
   Close errors can be observed through `unlock`. Retrying a failed close
   could act on a reused descriptor number.

The last reference controls release. Process death closes the holder's
descriptors even when no deferred call ran. Close-on-exec prevents an
ordinary executed child from retaining the lock. A descriptor duplicated
or inherited across a fork without exec can extend that lifetime. The
lock API exposes no duplication or explicit descriptor transfer.

Every acquisition opens a fresh description, so two acquisitions contend
even within one process. Keep the dedicated file stable while replacing
the actual data. Renaming or deleting the lock file and recreating the
name permits a second lock on a different file. This protocol coordinates
cooperating writers on local filesystems. It provides no network filesystem
guarantee, mandatory exclusion, write ordering or durability barrier.

Windows and Wasm return `LockUnsupported` for writable grants. There is no
fallback to exclusive marker creation. See the [host contract](../../HOST-ABI.md)
and [compile-time ownership tests](../../tests/test_file_lock_ownership.py).

## Private descriptor experiments

The lower-level experiments below act on existing descriptors or open
data files for updates. They remain private. The public operation opens
a dedicated lock file and provides no data access through the lock.

The prototype attempts one exclusive, advisory whole-file lock on a regular
file. It uses the held descriptor and does not reopen a path, move the cursor,
change file contents, or allocate a separate lock file. Competing callers
using the same OS locking mechanism see contention, even when they opened
another name for the same object. There is no waiting for a competing holder.
The OS operation itself may still take time, for example on remote storage.
Uncooperative file operations may still proceed under advisory locking.

The successful lock belongs to the open file description, lasts until its last
reference is closed, and survives rename or replacement of the original path.
Repeated acquisition on the same description is idempotent, not a counted
lock. A separate open of the same regular file contends. Duplicated or
inherited descriptors can keep the description alive after one descriptor
closes. The prototype offers no duplication, transfer, shared mode, explicit
unlock, timeout, or reentrancy count. Close releases a successfully acquired
lock through the OS existing close path. The file remains open after every
acquisition outcome.

A lock can only be acquired after opening the file. Truncating or replacing a
file when opening it can therefore happen before the lock is held. A future
public write-open route for locked updates must account for this ordering.
Filesystem/provider support and file rights can affect whether exclusive
locking is possible. There is no claim of lock interoperability across
providers that implement different lock mechanisms, or across network mounts.

## Private result contract

The interpreter adapter (`crank_lang/interpreter/file_locks.py`) and native C
prototype (`runtime/c/c_file_locks_runtime.h`) use the same return values.

| Value | Meaning |
| --- | --- |
| 0 | Exclusive lock acquired |
| 1 | Lock contended |
| -1 | Query or lock operation failed (includes invalid descriptor or nonregular file) |
| -2 | Locking unavailable from this provider |
| -5 | Permission denied |

Linux and macOS use `flock(LOCK_EX | LOCK_NB)` and retry interruption.
Contention (`EAGAIN` or `EWOULDBLOCK`) is distinct from other failures.
Providers without this operation, including Windows in this prototype, return
`Unavailable` for a nonnegative descriptor. A negative descriptor is always
invalid. Neither adapter fabricates success. The private [Node adapter](../../runtime/js/wasm-node-locks.mjs)
requires an explicit synchronous callback operating on the held descriptor.
The adapter retries interrupted descriptor checks and lock callbacks on the
same handle. A provider must report `EINTR` only when the operation can be
retried. Contention returns immediately. A missing provider returns
`Unavailable`. Tests use a native helper inheriting
the same open description, then verify contention and final-close release.
This subprocess is a test provider only. No Wasm or WASI import is installed.

The public directory operation reuses the POSIX locking mechanism and
translates these private outcomes into a handle or directory status.
The private result values above are not directory statuses. There is no
public `core:fs` operation to lock an existing guest file handle.

The private C fallback also builds as a freestanding wasm32 probe with zero
imports. It returns failure for negative handles and unavailable otherwise.
The POSIX test passes a locked descriptor to a child, closes the parent's
copy and removes the original name. A separate native process opening a
hard link observes contention until the child exits.

## Windows compatibility

Microsoft's [LockFileEx documentation](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-lockfileex)
describes three differences that affect this contract. Exclusive ranges
cannot overlap, even on repeated acquisition. A separate open cannot read
the locked bytes, even if the reader never attempts to take a lock. A child
that inherits the handle also lacks access to the locked region. Choosing
a range beyond the end of the file would still leave the repeated
acquisition and inheritance rules unresolved.

The [native comparison probe](../../tests/support/file-lock-contract.c)
checks repeated acquisition and a read through a second open on the local
filesystem. On Windows it calls `LockFileEx` directly for one byte with
immediate refusal, then explicitly unlocks and checks that the reader
regains access. The Windows adapter continues to return `Unavailable`.
A byte-range API would need separate ownership and release rules.

## Existing-file update experiment

The private interpreter helper `_open_locked_update` and
[native helper](../../runtime/c/c_file_update_runtime.h) model a trusted host
holding a directory descriptor and both directory rights (read and write).
The interpreter checks for integer rights and nonnegative signed 32-bit
descriptors before making host calls. Missing rights fail before lookup.
Neither helper accepts the implicit working directory. Both reuse the directory walk that rejects links and
parent traversal, then open the final name for reading and writing without
creation, truncation or append. They inspect and lock that same descriptor.

Only success transfers an owned descriptor at offset zero. Open failures
use the existing file statuses. A failed lock attempt, including contention,
closes the newly opened candidate and leaves the borrowed directory open.
Closing the directory walk's temporary handles also preserves the open
result, so a candidate remains available for locking even if cleanup reports
an error.
After a lock or truncation refusal, cleanup attempts one close and preserves
the original refusal even if close reports an error. The descriptor number
may have been reused by then, so retrying close could affect another file.
This differs from attempting a lock on a descriptor the caller already owns.
The caller can explicitly write or truncate after acquisition and must close
the file. The lock still follows the held object after a rename. It cannot
protect a replacement at the old name, prevent uncooperative writes or
guarantee crash recovery.

The [tests](../../tests/test_file_locks.py) exercise cross-process contention,
byte preservation, in-place updates, close, denial and unsupported Wasm
behavior. Directory rights are supplied by the test harness. A public API
would need to derive them from an actual capability and enforce consumption.

## Emptying an existing file under lock

The private `_open_locked_empty` and `uni_open_locked_empty` helpers acquire
the same read/write descriptor as the update experiment. Only after the
lock succeeds do they truncate that descriptor to zero bytes. A missing
file stays missing. A denied or contended open leaves the contents intact.
On truncation failure the helper closes the candidate, releasing its lock,
and returns the error without transferring a handle.

Success transfers the locked, empty file at offset zero. A rename between
acquisition and truncation leaves the operation attached to the original
file, including any hard links. A new file at the old name stays untouched.
The caller must close the descriptor after writing. Truncation is visible
immediately and a later write failure cannot restore the original contents.
Use this experiment only with cooperating writers that can tolerate an
empty or partially written file after interruption.

## Node locked updates

The private Node adapter offers `openLockedUpdate` and `openLockedEmpty`
with a borrowed directory, read/write rights, a byte path and a synchronous
lock provider. The provider borrows the candidate descriptor and must leave
its position and ownership unchanged. Only a successful result contains a
`handle`. Failure or contention closes the candidate, including when
truncation fails after acquisition.

The adapter uses the existing Linux directory walk through `/proc/self/fd`.
Missing directory support or a missing provider returns unavailable. If
opening the candidate fills a vacant standard stream, Node cannot relocate
the descriptor with `F_DUPFD_CLOEXEC`, so the adapter closes it and returns
unavailable. The experiment adds no host imports or `nodeFiles` methods.

The [Node test](../../tests/support/file-lock-node.mjs) uses a native
provider on an inherited descriptor. It exercises contention through a
hard link, failures after locking, and replacement of both file and
directory names while the original descriptors are held.

## Appending under lock

The private `_open_locked_append`, `uni_open_locked_append` and
`openLockedAppend` helpers open an existing regular file for write-only
append. They retain the update experiment's requirement for both directory
rights. A missing file stays missing, so a failed lock attempt cannot leave
a newly created file behind.

The kernel applies `O_APPEND` on each write. Seeking to the start or having
another writer extend the file before a write leaves existing bytes intact.
The lock contends with separate appends, updates and truncations through
the same locking mechanism. Cooperating writers must keep the descriptor
open for the whole record, including any retries after short writes.

The returned descriptor cannot read data. It still permits explicit
truncation where the host allows it, so this experiment does not grant an
append-only capability. It adds no guest API or import.
