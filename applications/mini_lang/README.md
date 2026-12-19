# Mini Lang

Mini Lang evaluates a postfix program from standard input. For example,
compute the total cost of three items at 125 cents each plus 50 cents shipping.

```sh
printf '125 =p 3 =q p q * 50 +\n' | ./crank run applications/mini_lang/main.crk
```

The program prints `425`. Separate words by ASCII space, tab, CR or LF.
At the start of a word, `#` starts a comment through the next LF.

| Words | Effect |
| --- | --- |
| `4`, `-17` | Push a decimal signed 32-bit integer. |
| `=x` | Pop and store a value in variable `x`. Any one lowercase ASCII letter works. |
| `x` | Push the stored value. Reading an unset variable is an error. |
| `dup` | Copy the top value. |
| `+`, `-`, `*`, `/` | Replace two values with their result. `7 2 -` gives 5. Division truncates toward zero. |
| `choose` | Replace a condition and two values with the first value if the condition is nonzero, otherwise the second. Both values are evaluated. |

The interpreter reads up to 4096 bytes plus one byte to detect excess input.
It walks the source once without recursion, holds up to 64 stack values
and keeps 26 variables in fixed storage. Every arithmetic result must fit
in a signed 32-bit integer.

Exactly one value must remain at EOF. Success prints that value and exits
with status 0. A program error prints the zero-based byte offset and reason
on stdout and exits with status 1. For example, `1 0 /` prints
`byte 4 division by zero`. A wrong result count points to EOF.

Run these checks from the repository root.

```sh
./crank test applications/mini_lang/main.crk --backend all
python3 -m unittest discover -s tests -p 'test_mini_lang.py'
```
