# Round-robin simulation

Run the ten-tick workload from the repository root.

```sh
./crank run applications/simulation/main.crk --memory-limit 64
./crank test applications/simulation/main.crk --backend all
```

The arrival tape is `ABC..A....`. Each letter submits a two-quantum job.
A dot submits nothing. At each tick the scheduler admits the arrival,
executes the oldest job for one quantum, then returns any unfinished job
to the back of the queue. An output dot marks an idle tick. Expect this
line on standard output.

```text
AABCBCAA..
```

The [deque](../../docs/reference/deque.md) holds at most three jobs in this
run. A 26-bit [bitset](../../docs/reference/bitset.md) reserves each letter
until its job completes. The second A reuses the first A's slot.
Both containers retain their storage across resets. The caller supplies
one output byte per tick. The simulation reads no clock.

The replay test interrupts the scheduler with an unfinished Z before each
of eight replays and checks every output byte. The refusal test uses one
queue slot. Submitting B while A is active reports `Full`, a duplicate A
reports `Busy` and lowercase a reports `InvalidJob`. None consumes a
quantum. An empty arrival completes A and frees the slot for B.

The retry test submits `ABCB..`. The second B reports `Busy` after the
prefix `AAB`, leaving the rest of the trace untouched and B and C queued.
Replaying `ABC...` on the same scheduler clears both jobs and produces
`AABCBC` in the same trace buffer.
