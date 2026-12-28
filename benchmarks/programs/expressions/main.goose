import os;

fn reject() {
    print("error");
    exit(1);
}

// Two signed 32-bit operands fit in a signed 64-bit intermediate.
fn checked(value: i64) -> i64 {
    if value < -2147483648 || value > 2147483647 { reject(); }
    return value;
}

fn skip_space(input: u8[:], pos: i64&) {
    while pos < input.len {
        let c = input[pos];
        if c != ' ' && c != '\t' && c != '\r' { break; }
        pos++;
    }
}

// Accumulate products before applying the preceding additive operator.
// Parentheses and pending unary minuses share the same nesting budget.
recursive fn expression(input: u8[:], pos: i64&, depth: i64) -> i64 {
    var total: i64 = 0;
    var term: i64 = 0;
    var subtract = false;
    var multiply = false;
    loop {
        skip_space(input, pos);
        var negatives: i64 = 0;
        while pos < input.len && input[pos] == '-' {
            negatives++;
            if depth + negatives > 32 { reject(); }
            pos++;
            skip_space(input, pos);
        }

        if pos == input.len { reject(); }
        var value: i64 = 0;
        if input[pos] == '(' {
            if depth + negatives >= 32 { reject(); }
            pos++;
            value = expression(input, pos, depth + negatives + 1);
            if pos == input.len || input[pos] != ')' { reject(); }
            pos++;
        } else {
            if input[pos] < '0' || input[pos] > '9' { reject(); }
            while pos < input.len && input[pos] >= '0' && input[pos] <= '9' {
                value = checked(value * 10 + (input[pos] - '0'));
                pos++;
            }
        }

        // Even a pair of negations would overflow on the first one.
        if negatives > 0 && value == -2147483648 { reject(); }
        if negatives % 2 == 1 { value = -value; }
        if multiply { term = checked(term * value); }
        else { term = value; }

        skip_space(input, pos);
        multiply = pos < input.len && input[pos] == '*';
        if !multiply {
            if subtract { total = checked(total - term); }
            else { total = checked(total + term); }
            if pos == input.len || input[pos] == '\n' || input[pos] == ')' { return total; }
            subtract = input[pos] == '-';
            if !subtract && input[pos] != '+' { reject(); }
        }
        pos++;
    }
}

fn main() {
    var input: u8[>..] = [];
    read_stdin(input, 1048577);
    if input.len > 1048576 { reject(); }

    var pos: i64 = 0;
    var count: i64 = 0;
    var sum: i64 = 0;
    while pos < input.len {
        skip_space(input, pos);
        if pos == input.len { break; }
        if input[pos] != '\n' {
            sum = checked(sum + expression(input, pos, 0));
            count++;
            if pos == input.len { break; }
            if input[pos] != '\n' { reject(); }
        }
        pos++;
    }
    print(count, " ", sum);
}
