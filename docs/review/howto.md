# How to run things

All commands run from the repository root. Requirements are in
[CONTRIBUTING.md](../../CONTRIBUTING.md): Python, Clang with wasm-ld, and Node
for the Wasm host.

## One program on each backend

```sh
./crank check program.crk                         # the checker only: prints the E-code or nothing
./crank run program.crk                           # interpreter
./crank run --backend native program.crk          # C through Clang, debug
./crank run --backend wasm program.crk            # Clang Wasm
./crank run --backend direct-wasm program.crk     # Direct Wasm
```

A file of `test "name" { ... }` blocks runs with
`./crank test program.crk --backend native` (the same four names). Each test
prints PASS or FAIL; a trap in one test does not stop the others.

Release builds, where checks are removed:

```sh
./crank build program.crk -o out --target native --release && out/program
./crank build program.crk -o out --target wasm --release --wasm-backend clang
./crank build program.crk -o out --target wasm --release --wasm-backend direct
node runtime/js/wasm-call.mjs out __run
```

## AddressSanitizer build

`./crank build` leaves the emitted C in `out/.native-cache`. Compile it again
with the sanitizers:

```sh
./crank build program.crk -o out --target native
clang -O1 -g -w -fsanitize=address,undefined -fsanitize-address-use-after-return=always \
      -pthread -I out/.native-cache out/.native-cache/*.c -lm -o out/san
ASAN_OPTIONS=detect_stack_use_after_return=1 out/san
```

Run LeakSanitizer outside a debugger or ptrace sandbox.

## Random programs

`tools/checks/fuzz_differential.py` generates small well-typed programs and
compares the printed bytes and the outcome on the four backends:

```sh
python3 tools/checks/fuzz_differential.py --seeds 0:200 --jobs 2
python3 tools/checks/fuzz_differential.py --seeds 0:200 --jobs 2 --release
python3 tools/checks/fuzz_differential.py --profile elision --seeds 0:100 --jobs 2
python3 tools/checks/fuzz_differential.py --profile locals --seeds 0:100 --jobs 2
python3 tools/checks/fuzz_differential.py --seed 17 --minimize
```

`tools/review/` holds the generators of the internal review. A seed always
gives the same program; exit code 1 means a finding, and the program is kept in
`--work`.

```sh
# stale accesses: the checker against a memory model
python3 tools/review/redirected_slices.py --seeds 0:200
# and the accepted programs on native, ASan, the interpreter and both Wasm backends
python3 tools/review/redirected_slices.py --seeds 0:200 --run
# removed bounds checks and removed overflow checks: the interpreter against the backends
python3 tools/review/bounds_programs.py --seeds 0:20 --backends native,wasm,direct-wasm
python3 tools/review/sum_programs.py --seeds 0:20 --backends native,wasm,direct-wasm
```

`tests/test_review_generators.py` runs 20 seeds of each as a smoke test.

## Reading a reject fixture

`tests/reject/<name>.crk` is a program the checker must refuse. Its first line
names the code, the second says why:

```crank
// expect: E172
// The arena of the owner cannot be reset through, or before the last use of, its allocator.
```

`./crank check tests/reject/<name>.crk` shows the diagnostic. To attack a rule,
copy its fixture and change it until it is accepted, then ask whether the
accepted program is still sound. `rg -l "expect: E172" tests/reject` lists all
fixtures of one code; `tests/pass/` holds the programs that must run and
`tests/trap/` the ones that must stop with a trap code.

## The whole gate

`./crank verify` runs the conformance suite on all backends with the sanitizer
builds. It is slow; [the CI guide](../guides/ci.md) has the phases.
