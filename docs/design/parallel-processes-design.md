# Several child processes at once (design)

Status: built.

- Built: slices 1 to 5: `process.Children` and the warning W300 (#332, [several programs at
  once](../reference/process.md#several-programs-at-once)) and `--jobs` of `applications/build_tool`
  (#333).
- Not built: what section 5 leaves out until a program asks: a time budget for `wait_any`, stopping
  one child, input for a child, process groups and `run_all`.

Approved by the owner on 2026-12-24 with all recommendations of section 6. It answers the first gap
that `applications/build_tool` found: no program in Crank could keep several commands running. Times
were measured once on a busy Linux machine; sizes are estimates.

**Proposal.** `core:process` gets an owner for running children, `process.Children`, with `start` and `wait_any`. One thread
starts commands and takes back whichever ends first. Tasks, the pool and the syntax stay as they are.

## 1. The problem

```text
let a = try spawn group, worker(host.process, "sleep 0.5", 1)     // four of these in a task.parallel scope
```

- It compiles, and the four run one after the other: 2.02 s with `--threads 4`. Only `crank effects` says so
  (`"runs": "caller", "because": "it calls host_process_run on line 85"`); `crank build` is silent.
- The number of tasks is fixed in the source (`spawn` in a loop is E309), and channels never wait. So even with tasks on the
  pool, a worker could not sleep until a target is ready.
- `build_tool` therefore has no `--jobs`. `process.pipeline_timeout` runs two programs, but joined by a pipe and on Linux only.

### Why process.run stays on the caller

A pool task may only do what no other task can see ([threads](threads-and-task-io.md), 1.1), so that the parallel result is
the sequential one. `host_process_run` is not on that list. The candidates for a technical reason, one by one:

| Suspect | Finding |
| --- | --- |
| Order of effects | **The real reason.** Two commands may write and read the same file; no compiler can see it |
| Descriptors that a child inherits | **A real fault once two threads start children.** `mkstemp` sets close-on-exec in a second call. With the check switched off for a trial, 376 and 403 of 1,200 children held a file of another one; with `mkostemp(..., O_CLOEXEC)` 0 in three runs |
| Capability | No obstacle: `ProcessAccess` is `Shareable`, several tasks may hold it |
| Signals, SIGCHLD | No obstacle: the runtime installs no handler and waits for its own process ids only |
| Output capture | No obstacle: each run has files and pipes of its own |
| Allocator | No obstacle: the system heap has a lock, and `posix_spawn` runs no code of ours in the child |
| Windows handles | No obstacle among our own launches: each passes an explicit list of three handles |
| Cancellation | Missing: a task that waits for a child does not see `task.Cancel`, and it holds its pool thread |

## 2. The change

```text
mut running = try process.children(mut heap)
while true {
    for at in order {
        if process.count(running) == jobs { break }
        if is_ready(plan, build, at) { try process.start(host.process, mut running, commands[at], at, KEPT_BYTES) }
    }
    match try process.wait_any(mut running, mut output, mut errors) {
        option.Option.None { break }                      // nothing runs any more
        option.Option.Some(ended) { try finish(host, plan, mut build, ended.tag, ended.status) }
    }
}
```

- **`start`** takes the right to run programs, a command, a number that the program chooses (`tag`) and the limit of
  `run_limited`. It returns after the launch. A command that cannot be started fails here and disturbs no other.
- **`wait_any`** sleeps until one child has ended, appends its output to two builders and returns its tag, status and
  truncation flags. If several have ended, the one started first comes first. It needs no right: only `start` can fill a `Children`.
- **`Children` owns its processes.** When it is destroyed, also by `try` or `fail`, it kills and reaps the direct children, as
  `run_timeout` does. No child is forgotten and no process id is used after its reaping. Helpers that a child started may
  live on. A trap runs no cleanup, so children then live on as well.
- **Why one owner and not a handle for each child:** a list of owners can be neither lent one by one nor used up in a loop today
  (gaps 2 and 7 of the build tool). One owner with tags avoids both.
- **Standard input** of these children is empty. Several of them reading one terminal would each get a random part.
- **Capture** stays as in `run_limited`: on Linux through pipes that are drained inside `wait_any`. A child that writes much while
  the program does other work pauses until the next `wait_any`; it cannot deadlock. On macOS and Windows the child
  writes to temporary files.
- **Waiting.** Ask each child for its end (`waitpid` with its id, `WaitForSingleObject` with 0), then sleep in `poll` or a nap of
  1 to 16 ms. A C trial on Linux ran 1,000 short children, 4 at a time: 0.52 to 0.57 s with `poll`, 0.56 to 0.63 s with naps
  alone, 0.49 to 0.60 s with `pidfd`. That is no clear difference, so one method can serve all three systems, without
  `SIGCHLD`, `kqueue` or the 64-handle limit of Windows. macOS and Windows were not measured.
- **Unused, it costs nothing:** the C text is added only when a program calls it, as for pipelines. On Wasm the import stays E209.

**The shape was tried.** A copy of `build_tool` got this loop over a stand-in for the calls, which runs a command at `start` and
hands back the last one first. It passes the checks without a language change, with 79 lines in and 29 out. On one graph of
four commands it kept the order of needs, ran nothing the second time and stopped after a failure. The stand-in does not
overlap commands, so real overlap through this API is not proven yet.

## 3. Alternatives

| | True `--jobs` | Safety and authority | Systems | Size | Verdict |
| --- | --- | --- | --- | --- | --- |
| **a. `process.run` on the pool**, by a build flag | No. Only waves: N tasks in the source, join all, again | The flag gives up "parallel equals sequential" for the whole build. Needs the `mkostemp` fix. A waiting task blocks a pool thread | all three | small: table, flag, report, tests | Not now. 2.02 s became 0.50 s in the trial, so it works for a fixed handful |
| **b. `run_all(commands, jobs)`** | No. The list is complete before the start | Good: one thread, right passed in | all three | about that of c, as it needs the same waiting inside | Later, as some 30 lines of Crank over c. `Buffer(ByteBuilder)` is E122, so results would be `Buffer(u8)` |
| **c. `Children`** | **Yes** | Good: one thread, right at `start`, killed with its owner | all three | 600 to 900 lines with tests and pages; the pipelines took 496 for Linux alone | **Recommended** |
| Channels that wait, and tasks in a loop | Yes, together with a | New ways to deadlock | all three | large | A design of its own |

Waves are no substitute: with two jobs, a chain of four 1 s targets beside one 4 s target takes 4 s when each starts as soon as it
is ready, and 7 s in waves.

## 4. A warning for scopes that cannot overlap

Proposed text: `no task of this scope can run beside another: each starts a program (process.run) and runs on the caller`.

- **What it takes.** The facts exist: `keep_effects_on_caller` notes a reason at each spawn, and `W330` shows how a warning reaches
  `check` and `build`. Missing are a mark of the scope at its spawns and a kind beside the reason text. About 100 lines with tests.
- **It has to be narrow.** Of 125 functions with two or more parallel spawns in the examples, applications and test programs, 59 have none that goes
  to the pool. Most are meant: tasks too short to gain, a join right after the spawn, or files and sockets that `--parallel-io` may
  still move. Warning on all of them would be noise.
- **Rule:** two or more spawns in a `task.parallel` scope, none on the pool, and each kept there by a program start. That is 0
  of the 59. File and network calls stay with `crank effects`, since `check` does not know the build flags.

## 5. Slices and bars

1. `mkostemp` in the capture, with a test that starts children from two C threads. Useful alone: a C host
   that starts a child on another thread at that moment can meet the fault today (from reading the code, not tried).
2. `children`, `start`, `wait_any`, `count` in the interpreter and on Linux and macOS.
3. Windows. Until then `start` fails there with `Failed`, and the page says so.
4. `build_tool --jobs N`, compared with its model for random graphs. The default stays 1.
5. The warning. It depends on nothing above.

Bars: programs that do not call it give identical C; four `sleep 0.5` with four jobs end within 0.7 s; no child holds a descriptor of
another; after an error in the middle no child is left; `--jobs 1` prints the same bytes as today; no budget is raised.
If slice 2 misses one of them, stop and report.

Left out until a program asks: a time budget for `wait_any`, stopping one child by its tag, input for a child, process groups, `run_all`.

## 6. Decisions

| Id | Question | Decided 2026-12-24 |
| --- | --- | --- |
| PP-1 | Build c, and neither a nor b now? | Yes. It alone gives a true `--jobs`, and b can follow in Crank |
| PP-2 | What happens to children whose owner is destroyed? | Kill and reap the direct ones. The other choice, waiting for them, can hang an error path forever |
| PP-3 | Standard input of children started this way? | Empty, unlike `process.run`, which passes it on |
| PP-4 | A warning only for program starts, or for every host call? | Only program starts |
| PP-5 | Slice 1 (`mkostemp`) at once, before the rest is decided? | Yes. It is a fault of its own |
