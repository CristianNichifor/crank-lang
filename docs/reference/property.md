# Replay a property check

Use `core:property` to test a predicate over a bounded sequence of generated
inputs. Supply a `u64` seed, a `usize` trial limit and a named function or
borrowed closure. A true result continues the run. The first false result
returns the original seed and the zero-based trial index. The runner
allocates no storage and requests no host grants.

This example deliberately tests a false claim about a six-sided die.
The counterexample appears on the sixth roll. Run just that case again
by calling the same predicate with the saved pair.

```crk test
import "core:property"
import "core:random"

fn never_three(trial: property.Case) -> bool {
    mut rng = property.generator(trial)
    let roll = 1 + random.below(mut rng, 6)
    return roll != 3
}

test "find and replay the first three" {
    match property.check(42, 64, never_three) {
        property.Outcome.Passed(_) { assert(false) }
        property.Outcome.Failed(trial) {
            assert_equal(trial.seed, 42)
            assert_equal(trial.index, 5)
        }
    }
    assert(!never_three(property.Case { seed: 42, index: 5 }))
}
```

For a property you expect to hold, assert the trial count in
`Outcome.Passed(count)` and report the seed and index before failing
the test in `Outcome.Failed(trial)`. A limit of zero succeeds without
calling the predicate. The limit bounds calls, so also bound any loops,
storage and input sizes inside the predicate. A trap terminates execution
before the runner can return an outcome.

Each call to `property.generator` starts a fresh `core:random` stream
at the seed plus the trial index modulo 2⁶⁴. Draw successive values from
one local generator per case. Earlier cases may draw any number of values.
For exact replay keep the same generator version, predicate and inputs,
including any captured state. To continue after a successful batch, add
the previous limit to the seed with wrapping arithmetic. Trial indices
start over at zero in the new batch.

See the [shuffle and replay fixture](../../tests/pass/property.crk) for
both a passing property and an early stop with a captured call count.
