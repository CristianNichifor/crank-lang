# Add missing trait methods

Request a quick fix on an incomplete `impl` (E222) and choose **Add missing
trait methods with assert(false) placeholders**. The language server uses
the declaration sites from the compiler, including unsaved edits to
imported traits. It adds the missing signatures in declaration order,
leaving existing implementations and inherited defaults alone.

**Replace every generated body before running the program.** Each
placeholder traps if called. A scalar stub also includes a return to
satisfy the type checker. The editor does not mark this action as preferred.

For example, after replacing the stub in `impl Reading for Gauge {}`,
the program could look like this.

```crk test
trait Reading { fn value(self: ref Self) -> i32 }
type Gauge { n: i32 }
impl Reading for Gauge {
    fn value(self: ref Self) -> i32 { return self.n }
}

test "read a gauge" {
    let gauge = Gauge { n: 17 }
    assert_equal(Reading.value(ref gauge), 17)
}
```

The action supports void, boolean, integer and floating-point results,
including those wrapped in a typed error. Write other results by hand.
The server rechecks the edited buffer including ownership and permissions.
An inaccessible type, an unconsumed owner, a stale diagnostic or another
compilation failure can prevent the fix. The action never adds imports
or grants.
