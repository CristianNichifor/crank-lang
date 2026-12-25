# Random numbers (`core:random`)

`core:random` provides a deterministic pseudo-random generator: xoshiro256**
(Blackman and Vigna) seeded through splitmix64. It belongs to `core:`, not
`base:`, because it is a library on top of plain integer code rather than part
of the freestanding runtime. The generator needs no OS: there is no global generator,
the caller owns the state and passes it as `mut`. A program that does not
import it carries none of its code.

The same seed gives the same sequence on the interpreter, native C, Clang Wasm
and Direct Wasm. The generator is not for cryptography; hashes, tags and derived keys
are in the experimental library [`libraries/crypto`](crypto.md). Programs choose their
own seeds, including material obtained explicitly through the host capability
below.

| Call | Result |
| --- | --- |
| `random.from_seed(seed)` | a `random.Random`; every `u64` seed, 0 included, is valid |
| `random.next_u64(mut rng)` | the next 64 uniform bits |
| `random.next_bytes(mut rng, mut into)` | deterministic bytes from successive words, low byte first. Each call discards any unused high bytes of its last word. An empty slice leaves the generator unchanged |
| `random.below(mut rng, bound)` | a uniform `u64` in `0..bound` without modulo bias (Lemire); R005 for `bound == 0` |
| `random.next_f64(mut rng)` | a uniform `f64` in [0, 1) with 53 random bits |
| `random.shuffle(T, mut rng, mut items)` | puts a `mut []T` in a uniform random order (Fisher-Yates) |

```crk test
import "core:random"

test "a seeded die and a shuffle" {
    mut rng = random.from_seed(42)
    let first = random.next_u64(mut rng)
    mut again = random.from_seed(42)
    assert(random.next_u64(mut again) == first)
    let roll = random.below(mut rng, 6) + 1
    assert(roll >= 1 and roll <= 6)
    let x = random.next_f64(mut rng)
    assert(x >= 0.0 and x < 1.0)
    mut cards = [5]u32 { 1, 2, 3, 4, 5 }
    random.shuffle(u32, mut rng, mut cards)
    mut total: u32 = 0
    for card in cards { total += card }
    assert_equal(total, 15)
}
```

Cases: `tests/pass/random.crk`.

## Host random bytes

Derive a `host.RandomAccess` from `Host` using `random.access(ref system)` and
pass that narrow authority to code requiring random bytes. The call only
obtains authority. `random.fill(ref source, mut bytes)` fills the entire
caller-owned writable slice from the host's random source, without allocating
Crank storage. It returns `random.Error!void` and requires the `random`
permission when a permission table is present. The host supplies the source.

```crk test no-run
import "core:random"

fn main(system: Host) -> random.Error!void {
    let source = random.access(ref system)
    mut bytes = [32]u8 { repeat 0 }
    try random.fill(ref source, mut bytes[0..bytes.len])
}
```

An authorized empty slice succeeds without asking the host. `RandomNotAllowed`
means missing rights or an explicit provider refusal, `RandomUnavailable` means
there is no supported provider, and `Failed` covers other provider errors.
On provider failure, the contents of the requested slice are unspecified and
must be discarded or refilled before using them as random bytes. Bytes outside
the slice remain unchanged. The host is contacted in chunks of at most
65,536 bytes and no fallback source is substituted. Seeded operations remain
available in freestanding programs.

On native Windows, builds that reach `random.fill` use `BCryptGenRandom` and
link against the system `bcrypt.lib` import library (`-lbcrypt` with the
Clang driver). When linking emitted C or a static library containing the
random runtime externally, include this dependency in the final executable
or DLL link. MSVC-compatible object files also carry the corresponding
linker directive.
