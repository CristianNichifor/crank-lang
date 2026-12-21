# Checking item documentation

Run `./crank test FILE.crk --docs --check-items --json` to check a file's
documentation and run its marked examples. The JSON report includes source
locations, resolved links and rendered constants.

```crk test
const MAX_BATCH: i32 = 8

/// Returns the smaller of [MAX_BATCH] ({MAX_BATCH}) and the requested count.
fn batch_size(count: i32) -> i32 {
    if count < MAX_BATCH { return count }
    return MAX_BATCH
}

test "limit batch" { assert_equal(batch_size(9), 8) }
```

- **E820** Keep the `///` block directly above a top-level declaration.
  A blank line separates the comment from its item.
- **E821** Check that a link names a visible declaration or member.
  Use Markdown code spans or escape the opening bracket for literal text.
- **E822** Put the name of a scalar or string constant inside braces.
  The documentation tool does not evaluate arbitrary expressions.

Only marked test fences run. Prose and links have no effect on generated
code. See the [documentation rules](../design/full-language-spec.md#verified-documentation).
