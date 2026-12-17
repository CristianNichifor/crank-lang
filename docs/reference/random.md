# Random numbers (`core:random`)

`core:random` is a deterministic pseudo-random generator: xoshiro256**
(Blackman and Vigna) seeded through splitmix64. It belongs to `core:`, not
`base:`, because it is a library on top of plain integer code rather than part
of the freestanding runtime, and it needs no OS: there is no global generator,
the caller owns the state and passes it as `mut`. A program that does not
import it carries none of its code.

The same seed gives the same sequence on the interpreter, native C, Clang Wasm
and Direct Wasm. It is not for cryptography. Seeding from OS entropy needs
authority, so it will come through a `Host` capability in a later slice; until
then a seed is a value the program chooses.

| Call | Result |
| --- | --- |
| `random.from_seed(seed)` | a `random.Random`; every `u64` seed, 0 included, is valid |
| `random.next_u64(mut rng)` | the next 64 uniform bits |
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
