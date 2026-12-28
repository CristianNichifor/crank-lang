import os;
import dictionary;

let INPUT_LIMIT = 64 * 1024 * 1024;

fn reject() {
    print("error");
    exit(1);
}

fn separator(byte: u8) -> bool {
    return byte == 32 || byte == 10 || byte == 9 || byte == 13;
}

fn main() {
    var input: u8[>..] = [];
    read_stdin(input, INPUT_LIMIT + 1);
    if input.len > INPUT_LIMIT { reject(); }

    // Keys borrow bytes from the completed input buffer.
    var counts = dictionary<const u8[:], i64> {};
    var words: i64 = 0;
    var most: i64 = 0;
    var squares: i64 = 0;
    var pos: i64 = 0;
    while pos < input.len {
        while pos < input.len && separator(input[pos]) { pos += 1; }
        let start = pos;
        while pos < input.len && !separator(input[pos]) {
            if input[pos] < 33 || input[pos] > 126 { reject(); }
            pos += 1;
        }
        if pos == start { break; }
        let count: i64& = counts.get_or_insert(input[start..pos], 0);
        count += 1;
        words += 1;
        squares += 2 * count - 1;
        if count > most { most = count; }
    }
    print("words ", words, " distinct ", counts.count, " max ", most, " squares ", squares);
}
