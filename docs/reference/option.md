# Optional values

Import `core:option` for `option.Option(T)`. Use `match` when the two cases
need different control flow. For a lookup followed by a transformation,
the library can pass a present payload to a borrowed closure.

```crk test
import "core:bytes"
import "core:option"

test "find the first byte after the separator" {
    let at = bytes.index_of("key=value", '=')
    let start = option.map(usize, usize, at, fn (i) { return i + 1 })
    assert_equal(option.unwrap_or_else(start, fn () { return 0 }), 4)
}
```

- `is_some(value)` borrows the option and tests for a payload.
- `unwrap_or(value, fallback)` evaluates the fallback before the call.
  `unwrap_or_else(value, fallback)` calls the fallback only for `None`.
- `map(T, U, value, transform)` converts `Some(x)` to `Some(transform(x))`.
- `and_then(T, U, value, lookup)` returns the `Option(U)` from `lookup(x)`
  directly. Both operations preserve `None` without calling the closure.

The last four functions consume the option. Pass `move value` when the
option contains an owner. The closure receives the payload by value and
can move it on or let it drop. These helpers allocate no storage themselves.
