# Extract a local variable

Select `price * quantity` in the return statement and choose **Extract variable**
in an editor connected to `crank lsp`.

```crk test
fn total(price: u32, quantity: u32, shipping: u32) -> u32 {
    return price * quantity + shipping
}

test "invoice" { assert_equal(total(4, 3, 5), 17) }
```

The action inserts `let extracted: u32 = price * quantity` just before the
return and replaces that occurrence with `extracted`. It chooses a fresh name
if needed. Rename the binding to describe its purpose.

Select a complete binary expression on one line in a function or test body.
The statement must start its own line directly in the body. A return can
supply the entire expression. In a `let` or `mut` initializer, select a
proper subexpression. Only the first evaluated part qualifies. For example,
extracting `price * quantity` from `shipping + price * quantity` is unavailable.

The action accepts binary trees over numeric or Boolean names and literals.
It leaves calls, loans, moves, short-circuit right operands and nested blocks
alone. It rechecks the edit against open documents, including ownership, and
compares the typed expression with the original after substituting the
binding back into the tree.
