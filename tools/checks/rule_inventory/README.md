# Source-shape inventory

Measure how the same small computation fares when the spelling changes.
Each case is a complete program. Run from the repository root with the
compiler's Python environment.

```sh
python3 tools/checks/rule_inventory/run.py
python3 tools/checks/rule_inventory/run.py --compare
python3 tools/checks/rule_inventory/run.py --all-backends --compare
python3 tools/checks/rule_inventory/run.py --source loop/negated
```

The first command prints all measurements as JSON. `--compare` prints only
changed rows, with the original and new measurements side by side. Use
`--check` for the same comparison with exit status 1 on any difference,
including an improvement. The optional four-engine check needs Clang, the
Wasm toolchain and Node. It compares stdout bytes and successful exit on
the interpreter, native, Clang Wasm and Direct Wasm for every accepted case.
Any disagreement fails the run. The ordinary unit tests assert semantic
controls independently of that historical comparison.

## Baseline

[baseline.json](baseline.json) records the checker and emitters at
`b3734a30bdf3004cbfad678671ccc9d0c37f965a` with the programs in this
directory. Fifteen of the nineteen programs compiled, and their outputs
agreed on all four engines. Four were rejected. These are selected examples.
Their frequencies do not estimate the fraction of all source rules, rejected
user programs or compiler cost.

| Family | What to compare | Relevant implementation |
| --- | --- | --- |
| loop | Summing an empty and a two-byte slice. Direct, reversed, plus-zero and saved-length guards remove the element check. The negated guard keeps one. | [Guard facts](../../../crank_lang/ir/bounds_facts.py), `bound_facts` |
| offset | Reading the following byte. Both parenthesizations of adding zero and one keep a check. Direct, commuted and reversed forms remove it. | [Index use](../../../crank_lang/ir/bounds_facts.py), `view_index_proven` |
| split | Calling a writer with two writable subslices. Equal and affine endpoints pass. The nonlinear pair is disjoint wherever its checked endpoints succeed but rejected with E112. | [Span comparison](../../../crank_lang/frontend/frontend.py), `bound_at_most` and `disjoint_spans` |
| dispatch | Passing 42 through a borrowed trait method. Scalar and flat record arguments work. Nested record and borrowed slice arguments receive E228. | [View admission](../../../crank_lang/frontend/dyn_views.py), `_declare_view`, and [lowering](../../../crank_lang/frontend/dyn_lowering.py) |

The current compiler also accepts nested record and borrowed slice arguments.
The `dispatch/borrowed` method retains its slice read check because the
callee has no proof that every input contains at least one element.

`offset/too_weak` deliberately fails to prove the final byte available.
On a one-byte slice and index zero it would trap, so its retained check
matters even though the two safe sample inputs agree with the other forms.
`split/overlap` deliberately shares a byte. It must remain rejected.
The nonlinear split uses the same split point as the affine one only
for the chosen input. Compare acceptance separately from output.

## Reading changes

- Rejected cases report the first compiler diagnostic code and line.
- Accepted cases include printed lines and interpreter execution steps.
  Steps are the interpreter budget counter on these inputs. Use separate
  native or guest profiling to estimate CPU work.
- The [native bounds report](../../../crank_lang/tooling/bounds_report.py)
  records distinct element sites with retained checks in `kept` and sites
  with no check in `proven`. `emitted` counts checks across emitted copies,
  before Clang optimization. Range checks on slice construction and
  overflow checks are outside these numbers. The split examples still
  check the two element writes in the callee.
- Review changed diagnostics, source locations and missing facts before
  attributing a count change to an optimization. Keep the source generator
  identical between runs. When changing a probe, rerun both compilers on
  that generator and document the new reference revision. Do not refresh
  the historical baseline merely to absorb differences.
