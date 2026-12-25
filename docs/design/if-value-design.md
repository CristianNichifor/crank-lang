# `if` as a value (design)

Status: proposal.

- Not built: everything. The recommendation is not to build it now.

**Recommendation: do not build it now.** Program authors ask for it. But the part that is safe to add
would shorten 42 places in 37,609 lines, and needs a new lazy operator in about 18 compiler files. The larger gain, that a forgotten
case is an error, comes from `match` as a value, which this subject leaves out. If the owner wants the form anyway, sections 3 to 6
describe the smallest version worth having.

Written 2026-12-25 on e8d952d63. Counts are measured by a script over the syntax tree. Costs are estimates.

## 1. What holds today

```text
let x = if a { 1 } else { 2 }          // E002 Expected an expression, found '{'
let x = match n { 1 { 10 } _ { 20 } }  // E002, the same
let x: i32                             // E002 Expected '=': no declaration without a value
mut x = a   if c { x = b }             // accepted for numbers, records, enums, owners
mut v = text   if c { v = other }      // E170 when text is a []u8: a local view is read-only
```

- The gap is unchanged. For a view the ways left are a function with two `return` or an index.
- [language-gaps](../status/language-gaps.md) 4.1 rule 5 says that a value is "produced by assignment in each arm;
  definite-assignment already covers it". That is wrong: a local needs a first value, so a forgotten branch keeps that value silently.
- The earlier design work found is that rule and section 4 of [syntax ergonomics](syntax-ergonomics.md), which counted 33 defaults
  and 7 choices in the tree of that time. No separate page was found in the branches and worktrees.

## 2. Evidence

| Shape in `applications/`, `core/`, `base/` | Places | Better as a value? |
| --- | --- | --- |
| `mut` that one later `if` sets at most once, any shape | 174 | not all; see the next rows |
| the same with a `match` | 33 | out of scope here |
| of these, and of `mut` that change again: `mut x = a`, then at once `if c { x = b }` | about 108 | sorted by a script, in the next three rows |
| ... and never changed again, fits in 110 columns, `c` and `b` do not read `x` | 41 | **yes** |
| ... a smaller or larger of two numbers | 19 | no: a function `min` says it better |
| ... reads the default, changes later, or is too wide | 48 | no |
| `mut x = none`, then `if c { x = a } else { x = b }` | 1 of 2 | **yes** |
| `if c { return a } return b` | 203 | no: the early return is the style of the tree |
| two calls that differ in one argument | 18 | only if every expression position is allowed |

So 42 places (25 in applications, 17 in core) get better. They save 42 lines and turn 42 of 1,873 `mut` into `let`.
207 `mut` exist only to choose a value, which is the better argument for the form. Most of them do not fit one expression for each branch.

```text
// table_store/store/fold.crk, 2 lines to 1
mut start = old
if group.dropped { start = layout.NO_ROOT }
let start = if group.dropped { layout.NO_ROOT } else { old }

// core/ordered_map.crk, 4 lines to 2
mut child = node.right
if promote_left { child = node.left }
mut inner = tree.nodes[child - 1].left
if promote_left { inner = tree.nodes[child - 1].right }
let child = if promote_left { node.left } else { node.right }
let inner = if promote_left { tree.nodes[child - 1].right } else { tree.nodes[child - 1].left }
```

## 3. The rules, if it is built

**Grammar.** `let NAME [: T] = if COND { EXPR } else { EXPR }`. `else if COND { EXPR }` may be repeated. `else` is required. Each branch
holds one expression and no statement. The form stands only as the whole value of a `let`. It is refused after `mut`, `=`
and `return`, as an argument, in a field and in an operand (E002, with the `let` form as help). So is `match` as a value.
Each job keeps one spelling: a value chosen once is a `let`, one that changes is a `mut`, an early end is a `return`.

**Types.** All branches have one type. An annotation is expected of each branch. Without one, the first branch gives the
type, and a literal takes the type of the branch that is not a literal. Anything else is E103 at the later branch. Error unions
are not widened. A branch of type `void`, `mut T`, an allocator or an arena is refused.

**Evaluation.** The condition runs once, then exactly one branch.

**Ownership.** An owner by name needs `move`. After the statement a local that one branch moved counts as moved, as after an `if`
statement (E160); a `MustConsume` value must be moved on every path or on none (E331). A branch that makes an owner hands it to the `let`.

**Views.** The result borrows what any branch borrows: the union, as `catch` does today. A view of a temporary made in a branch is
E171.

**Cleanup.** Temporaries of a branch end with the branch, except the value. `defer` cannot stand in a branch, since it is a statement.

**Leaving.** `try` is allowed in a branch, as after `and`. `fail`, `return`, `break`, `continue`, and a `catch` that
binds, has a block or leaves are refused in a branch (E314): the parser moves such a `catch` before its statement, where the condition
has not been tested.

## 4. Backends and tools

- **All backends.** `and`, `or` and `catch` are the only lazy operators. Each has one unconditional and one gated operand. This form
  has a condition and two gated operands, so the shared sequence needs a new shape. The files that treat `catch` as a special
  case show what must change: the checker, ownership, origins, the interpreter, the shared sequence, five IR
  verifiers, the C emitter (native and Clang Wasm), Direct Wasm and others.
- **A cheaper lowering** would be a hidden `mut` slot and an `if` statement. It works for numbers. For owners and views it needs a
  slot without a value, which the IR does not have, and an assignment that joins two origins.
- **Formatters.** Python: little changes. Crank: its parser and its check of `catch` positions need the form.
- **Editor server.** Hover, completion and the action that extracts a function must look into both branches.
- **Compile cost.** One token test for each `let`. Programs without the form must give identical C and Wasm.

## 5. The case against, and the alternatives

- **It is a second way to write the same thing.** `mut` with an `if` stays legal and stays necessary for 48 of the 108 places. A reader
  meets both, and the formatter cannot turn one into the other.
- **It invites the next step:** why may an argument or a `match` not do it?
- **The counterargument is real.** The type checker's author ranks `if` and `match` as values first of all wishes: a sentinel such as
  `ids.NO_ITEM` hides a forgotten case. But `if` alone leaves out the 13 places there that use `match`.

| Alternative | Judgement |
| --- | --- |
| A library `min` and `max` for integers | Removes 19 of the 108 places. No syntax. Two applications already wrote their own |
| `let x: T`, set once in every branch | Covers all 207 places and `match`, and finds the forgotten branch. Needs a check of definite assignment, and a view set in two places. The better start if this subject returns |
| `if` and `match` as values together | Covers the checking gain; about twice the work |
| Correct rule 5 of language-gaps 4.1 | Do it in any case |

## 6. Slices, if it is built

| Slice | Size | Tests |
| --- | --- | --- |
| 1. Grammar, types, ownership, origins, IR and verifiers, interpreter | L | accept: numbers, records, owners with `move`, views, `try`, `else if`. Refuse: no `else`, two types, a statement in a branch, the form outside `let`, a leaving `catch`, use after a move in one branch, a view of a temporary, writing to storage that either branch borrows |
| 2. C emitter and Direct Wasm | M | the same programs on four backends, with the address and undefined-behaviour sanitizers; random programs of `tools/checks/ownership_programs.py` |
| 3. Both formatters, editor server, SPEC.md | M | `tests/test_formatter_application.py`, layout and editor tests |
| 4. Use it in the 42 places | S | identical output; no budget raised |

## 7. Questions for the owner

1. Build it now? **Recommended: no.**
2. Add `min` and `max` for integers to the library? **Recommended: yes**, as a small task of its own.
3. If the subject returns, start from `let x: T` with a check that every path sets it? **Recommended: yes**, since it also covers `match`.
4. What reopens it? **Recommended:** a program in which a forgotten branch caused a wrong result, or a need to choose between views in many places.
