# File pipeline

Count bytes, LF characters, words and the longest word in one file, or
[compare two files](#compare-two-files) byte by byte. Two more commands
[compare](#compare-with-a-deadline) or [copy](#copy-with-a-deadline)
under a cooperative deadline.

## Count words

Words are runs of bytes separated by ASCII whitespace (space or bytes 9 through
13). Lengths are in bytes. NUL and non-UTF-8 bytes are ordinary word data.

```sh
./crank build applications/file_pipeline/main.crk --target native --threads 2 -o outputs/pipeline
printf 'red green\nblue' > outputs/colors
outputs/pipeline/program outputs/colors
```

```text
bytes 14 lines 1 words 3 longest 5
```

The caller opens the named path through the host's read capability and
fills two reusable 8 KiB buffers in order. With `--wide FILE`, full batches
contain four 8 KiB blocks. Build with `--threads 4` so up to four participants,
including the caller, can scan those blocks concurrently.

```sh
./crank build applications/file_pipeline/main.crk --target native --release --threads 4 -o outputs/pipeline
outputs/pipeline/program --wide outputs/colors
```

Only the CPU scans borrow the buffers. They finish in a task scope before
the next read, and the caller combines their results in file order. The final
batch schedules scans only for blocks that contain data. A short
read is filled until the block reaches 8 KiB or the stream ends. The default
buffers hold up to 16 KiB, and wide mode holds up to 32 KiB. A pipe may block
until the corresponding batch fills or its writer closes. Both modes emit
their summary after EOF. A lone argument named `--wide` is still a file path.

Each scan keeps the lengths of its first and last unbroken word fragments.
Combining two adjacent results joins those fragments and subtracts one
word when a word crosses the boundary. The merge preserves a prefix or
suffix that covers a whole block. A word can therefore span any number
of batches without allocating space for the word. The caller emits a
single summary after successful processing and close. A read failure stops
the pipeline before the incomplete batch is scanned. Earlier batches have
already joined, and the caller closes the file while preserving the original
error. Invalid arguments and file errors produce a diagnostic on stderr and
exit status 1.

Use `--threads 1` for a sequential native build. The interpreter and
both Wasm backends use the sequential fallback. The interpreter may
need a higher `--steps` budget for large inputs.

## Compare two files

Use `--compare LEFT RIGHT` to print the zero-based offset of the first
different byte. If one file is a prefix of the other, the offset is the
shorter length. Comparison includes NUL and non-UTF-8 bytes.

```sh
./crank build applications/file_pipeline/main.crk --target native --threads 2 --parallel-io --build-facts -o outputs/compare
printf 'red' > outputs/left
printf 'redder' > outputs/right
outputs/compare/program --compare outputs/left outputs/right
```

This prints `different 3` and exits with status 1. Equal files print
`equal` and exit with status 0. Bad comparison arguments or a file error
produce a diagnostic on stderr and status 2. A lone `--compare` still
names a file to scan.

The two tasks each fill one 8 KiB buffer, repeating short reads until the
block is full or the file ends. Both tasks finish before comparison or
error reporting, with the left read checked first. A pipe may block until
enough data arrives or its writer closes.

The default build reads on the caller. To opt in to
[parallel file I/O](../../docs/design/threads-and-task-io.md#parallel-file-io)
on hosted Linux, macOS or Windows, use the flags above with stable,
independent regular files. Follow the
[Windows held file requirements](../../docs/design/threads-and-task-io.md#windows-file-reads).
If the paths refer to the same file, including through hard links, or
identity cannot be established, the caller reads in spawn order.

`crank effects` marks the two tasks in `compare_files` as `io_candidate`.
A parallel build with `--build-facts` lists the pair under `guarded_io`
in `build.json`. These reports describe eligibility. The runtime checks
the open files on each visit to the task scope.

## Compare with a deadline

Use [timed_compare.crk](timed_compare.crk) with an unsigned 32-bit budget
in milliseconds and two paths. This command uses the host monotonic clock.
The original comparison keeps its parallel file eligibility and does not
require a clock.

```sh
mkdir -p outputs
printf 'red' > outputs/left
printf 'redder' > outputs/right
./crank run --backend interpreter applications/file_pipeline/timed_compare.crk -- 5000 outputs/left outputs/right
```

This prints `different 3` and exits with status 1. Equal files print
`equal` and exit with status 0. A zero budget expires before the first
read. The command exits with status 2, leaves stdout empty and writes
`deadline exceeded, verified bytes 0` to stderr.

One sequential task uses a single deadline from after both opens through
the last block. Each left read requests at most the remaining space in
an 8 KiB block. The task compares that fragment against one or more
right reads before requesting more left data. A different byte decides
the result even if either writer stays open. After left EOF, the task
reads at most one byte beyond the matching prefix. It still needs right
EOF to confirm equality.
It checks the token before each read and before comparing each fragment. On native Linux, `fs.read_cancellable` also limits the
wait for input on an open FIFO with an exclusive reader. An idle writer
can stay connected while the comparison times out. This wait leaves the
descriptor flags unchanged. A competing reader can take ready bytes before
the read, and a regular file read can still block past the deadline.
Opening and closing files can also block outside this budget.

Only complete matching blocks count toward the verified prefix on timeout. For example, if
the first 8192 bytes matched and the next right read expires, both file
positions can be ahead of 8192. The diagnostic still reports 8192. Both
handles are closed once, with any earlier read or task failure taking
precedence over a close error. No incomplete comparison prints a verdict.

## Copy with a deadline

[Timed copy](timed_copy.crk) takes a millisecond budget and two paths
beneath the working directory. Use a directory whose names you control.
The destination may already exist. Its sibling `DESTINATION.part` must
be free. The command creates that sibling exclusively and never reuses or
deletes a file that was already there.

```sh
mkdir -p outputs
printf 'red' > outputs/source
./crank run --backend interpreter applications/file_pipeline/timed_copy.crk -- 5000 outputs/source outputs/copy
```

A successful copy prints `copied 3` and exits with status 0. A failed
transfer prints its first error on stderr and exits with status 2. A
zero budget reports `deadline exceeded` and leaves the destination intact.

Pass `--progress` before the millisecond budget to show the phase and byte count on
failure. For example, a disk that fills during the second block can
produce this diagnostic.

```text
file write failed
write, 8192 bytes in completed writes, destination unchanged
```

The phase identifies the operation that failed or noticed cancellation.
The byte count includes only writes that returned successfully. The host
may have accepted a prefix of the failed block too. A publication failure
can report the entire input length while leaving the old destination
intact. This count cannot be used as a resume offset. Success output
and exit codes stay the same with either invocation.

One sequential task uses an 8 KiB buffer. Its cancellation token covers
both reads and writes across every block. The task checks again after
each write, including the last short block. A blocking call can outlast
the budget. On native Linux the runtime checks the deadline before
retrying a short or interrupted write. Any prefix already accepted by
the staging file stays out of the completed count if the retry expires.
The command never retries a failed block. It closes the staging file and attempts to
remove it on failure. If cleanup fails, the staging file may remain.
For transfer or source-close failures, `--progress` also reports an error
removing the staging file, for example `could not remove the .part file
(permission denied)`. The original error still comes first. Before retrying,
check that no copy is active and that `DESTINATION.part` belongs to the failed
copy. Move it aside or remove it only after confirming both. A retry never
overwrites an existing staging file.

The budget covers the transfer. Opening the files, closing the source,
syncing and closing the staging file and replacing the destination can
take additional time. Publication uses `dir.Publication.FileOnly`. It
does not preserve old file metadata or sync the parent directory.

### Stop a copy from another process

Pass `--cancel-file PATH` before the millisecond budget and after
`--progress` when using both. Choose a separate regular file under the
working directory. Use a distinct name that cannot alias the input,
destination or staging file. Keep its parent directory present.

```sh
mkdir -p outputs
printf 'red' > outputs/source
printf 'stop' > outputs/cancel
./crank run --backend interpreter applications/file_pipeline/timed_copy.crk -- --progress --cancel-file outputs/cancel 5000 outputs/source outputs/copy
```

This reports `task cancelled` and exits with status 2. To stop an active
copy, create the marker while the copy runs and keep it present. The
command only opens and closes the marker. Its contents are ignored and
the caller is responsible for removing it before another run. A missing
marker allows the transfer to continue. Other lookup errors stop the copy.

The spawned task checks before reading the first block, between short
reads, before each write and after each block, including the final short
one. A marker
observed at any of those checks cancels publication and triggers the
same cleanup as a deadline. An earlier write failure wins, even if a
partial write coincided with the marker appearing. At a check, an
already expired deadline takes precedence over opening the marker.

This is cooperative. A blocking read, write or marker lookup can delay
the next check indefinitely. Use ordinary local files. A signal after
the last check cannot stop publication. With no `--cancel-file`, there
are no extra file lookups.

## Resume after cancellation

[checkpoint.crk](checkpoint.crk) demonstrates reading a one-byte header
and resuming at the payload after cancellation. It uses a sequential
executor and a fixed test clock so the result does not depend on timing.

```sh
mkdir -p outputs
printf 'AB' > outputs/packet
./crank run --backend interpreter applications/file_pipeline/checkpoint.crk -- outputs/packet
```

```text
header 1 65
task cancelled 170
deadline exceeded 170
resume 1 66
```

The first task reads `A` before the caller requests cancellation. Its
join returns one byte. The next spawn in the same scope is cancelled.
A new scope with a zero-duration deadline also stops before reading.
Both leave the destination byte at its initial value of 170. An ordinary
read on the same handle returns `B`, showing exactly where the file
cursor stopped. A count of zero in either read means EOF.

See [file effects at a join](../../docs/design/threads-and-task-io.md#file-effects-at-a-join)
for partial reads, failed writes and deadline races. The comparison
command keeps its original `join_all` policy and has no timeout.

## Native measurements

For the counting modes on Linux x86-64, release builds read 64 MiB of cached binary data
generated with Python 3.14 `random.Random(372).randbytes(64 << 20)`.
Each cell is the median wall time in milliseconds of 15 interleaved runs
after one warm-up, including startup. The baseline is #372. Every run
produced the same summary.

| Participants | Previous two blocks | Current default | `--wide` |
| ---: | ---: | ---: | ---: |
| 1 | 140.7 | 138.8 | 138.6 |
| 2 | 191.2 | 135.1 | 126.4 |
| 4 | 190.1 | 169.2 | 131.1 |

The scan now records the prefix at the first separator. Wide batches
reduced elapsed time at two and four participants on this input. Two
participants were slightly faster than four in wide mode. For 128-byte
inputs, medians ranged from 1.06 to 1.15 ms. For 16 KiB, they ranged
from 1.16 to 1.50 ms. The two-block default keeps the smaller pipe wait
and buffer limit.

```sh
./crank effects applications/file_pipeline/main.crk
./crank test applications/file_pipeline/main.crk --backend all
python3 -m unittest tests.test_file_pipeline tests.test_file_pipeline_admission tests.test_timed_copy
```
