# Extract a scalar expression into a function

In a checked source buffer, select the entire expression after `return` or
the right side of a local initializer. Choose **Extract function**. For
example, selecting `count * unit` in `return count * unit` produces a
private helper at the end of the file and a call at the selection.

```crk test
fn total(count: u32, unit: u32) -> u32 {
    return extracted_fn(count, unit)
}

test "invoice" {
    assert_equal(total(3, 25), 75)
}

fn extracted_fn(count: u32, unit: u32) -> u32 {
    return count * unit
}
```

The action passes each distinct input by value in first-use order. The
helper name gets a numeric suffix if needed. Rename it to describe the
operation. A trap in the extracted calculation now points into the helper.

Select a single-line binary expression in a statement directly inside a
function. Inputs must be numeric or Boolean locals or ordinary value
parameters. Calls, field access, loans, short-circuit operators and
partial expressions are excluded. For a first-evaluated subexpression,
try [extract variable](extract-variable.md).

The server checks the edited program against open documents, including
ownership checks. It compares operand types, operations and argument order
before offering the edit. The original source stays unchanged until you
apply the action.
