# Search sorted slices

Use `core:sort` for `is_sorted`, `lower_bound` and `binary_search`.
Use `core:search` to find the whole run of matching keys or a partition
boundary. All indices are relative to the supplied slice.

```crk test
import "core:search"

test "count repeated scores" {
    let scores = [5]i32 { 3, 5, 5, 5, 8 }
    let run = search.equal_range(view(scores), 5)
    assert_equal(run.end - run.start, 3)
    assert_equal(search.upper_bound(view(scores), 5), 4)
}
```

- `upper_bound` returns the first index strictly after the key in
  `sort.Ordered` order, or the slice length if none follows.
- `equal_range` returns a `search.Range` covering `start..end` with
  `end` excluded. Equivalent keys compare less in neither direction.
  A miss gives the insertion index in both fields.
- `partition_point` accepts a borrowed predicate on a shared reference
  to each probed element. It returns the length of the initial true run.
  All following elements must test false.

The first two operations require sorted input. The algorithms assume these
preconditions without scanning for violations. They allocate no storage,
leave the slice unchanged and need logarithmically many comparisons.
An empty slice gives zero for every index and makes no calls to the predicate.

See the [descending job queue example](../../tests/pass/search-ranges.crk)
for a custom order and a predicate capturing a threshold.
