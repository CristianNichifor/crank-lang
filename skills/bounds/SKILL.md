---
name: bounds
description: Investigate retained native bounds checks in Crank and validate a safe source or compiler change.
---

# Explain a retained check

```sh
./crank --explain-checks tests/pass/index-by-ref.crk --json
python3 -m unittest discover -s tests -p 'test_explain_bounds.py'
```

1. Save the original JSON. Match the file, line, column and operation.
   Read the missing fact. A report describes native lowering for this build.
2. Compare the exact index, signedness and storage length at the guard and
   the use. Check intervening writes, aliasing calls and loop exits. A guard
   on a different slice or an earlier value cannot justify removal.
3. Prefer a direct range over the storage or a stable local length where
   equivalent. Preserve the order of effects and the specified trap behavior.
   Do not add unsafe access or assume a proposed contract is implemented.
4. Run the same command after the change. Compare empty, last-valid and
   first-invalid cases on all backends. Place a trapping control in its own
   invocation. Record the surviving checks and any added work outside the loop.

See [diagnostic explanations](../../docs/reference/diagnostic-explanations.md).
