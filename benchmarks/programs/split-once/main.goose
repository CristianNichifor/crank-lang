import os;

fn main() {
    var input: u8[>..] = [];
    read_stdin(input);

    var matched: u64 = 0;
    var missing: u64 = 0;
    var left_bytes: u64 = 0;
    var right_bytes: u64 = 0;
    var left_sum: u64 = 0;
    var right_sum: u64 = 0;

    // Commit the left side only when the line's first '=' arrives.
    var start: i64 = 0;
    var pending: u64 = 0;
    var found = false;
    for i in input.len {
        let byte = input[i];
        if byte == 10 {
            if !found { missing += 1; }
            start = i + 1;
            pending = 0;
            found = false;
        } else if found {
            right_bytes += 1;
            right_sum += byte as u64;
        } else if byte == 61 {
            matched += 1;
            left_bytes += (i - start) as u64;
            left_sum += pending;
            found = true;
        } else {
            pending += byte as u64;
        }
    }
    // EOF ends a line even on empty input or immediately after LF.
    if !found { missing += 1; }
    print(matched, " ", missing, " ", left_bytes, " ", right_bytes, " ", left_sum, " ", right_sum);
}
