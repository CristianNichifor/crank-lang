# Iterating JSON objects and arrays

Use `json.children` to check the complete input before processing its
immediate children. Bind the view to a name first. The same view can be
used in multiple loops. A loop scans forward with a fixed-size cursor,
so visiting every element takes linear time and no heap allocation.

```crk test
import "core:json"
import "core:json_number"

test "sum repeated fields in an object" {
    let entries = try json.children("{\"n\":1,\"skip\":false,\"n\":2}")
    mut sum: u64 = 0
    for entry in entries {
        if entry.key != "\"n\"" { continue }
        sum += try json_number.read_u64(entry.value.raw)
    }
    assert_equal(sum, 3)
}
```

A key comparison like this one checks the original quoted spelling.
For example, `"\u006e"` is an escaped
spelling of `"n"`. Use `json.decode_string` to compare decoded keys in a
caller-provided byte slice, or `json.lookup` to find the first matching
decoded name.

For an array, `entry.key` is empty. The raw view of an immediate child
includes any nested container delimiters and internal whitespace. To walk
a nested container, bind `try json.children(entry.value.raw)` to a new name.
Keep the source bytes alive and unchanged while using any borrowed view.

Call `json.container_kind(entries)` to distinguish arrays from objects even
when they have no children. The [JSON Lines example](../../examples/json-lines.crk)
splits a batch of sensor readings into lines, checks that each nonempty line
contains an array and counts the readings at or above a threshold.

The [count workload](../../benchmarks/json-children/main.crk) walks a
validated object repeatedly. Each round sums nine bytes of quoted keys
and ten bytes of values, including both occurrences of a duplicate key.

```sh
./crank test benchmarks/json-children/main.crk --backend all
python3 tools/profiling/wasm_instruction_profile.py benchmarks/json-children/main.crk --function verify --rounds 0 64 --engine direct
```
