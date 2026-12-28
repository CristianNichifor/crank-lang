import os;
import dictionary;

struct Group { count: u64, sum: u64 }

fn key_byte(b: u8) -> bool {
    return (b >= 97 && b <= 122) || (b >= 48 && b <= 57) || b == 95;
}

fn aggregate() -> bool {
    var input: u8[>..] = [];
    let limit: i64 = 64 * 1024 * 1024;
    if read_stdin(input, limit + 1) && input.len > limit { return false; }

    // Keep keys as slices of the completed input buffer.
    var groups = dictionary<u8[:], Group> {};
    var rows: u64 = 0;
    var total: u64 = 0;
    var top: u64 = 0;
    var squares: u64 = 0;
    var pos: i64 = 0;
    while pos < input.len {
        let start = pos;
        while pos < input.len && key_byte(input[pos]) {
            pos += 1;
            if pos - start > 16 { return false; }
        }
        if pos == start || pos == input.len || input[pos] != 44 { return false; }
        let key = input[start..pos];
        pos += 1;

        let digits = pos;
        var value: u64 = 0;
        while pos < input.len && input[pos] != 10 {
            let b = input[pos];
            if b < 48 || b > 57 || pos - digits >= 10 { return false; }
            value = value * 10 + (b - 48);
            pos += 1;
        }
        if pos == digits || value > 4294967295 { return false; }
        if pos < input.len { pos += 1; }

        let group: Group& = groups.get_or_insert(key, Group { 0, 0 });
        group.count += 1;
        group.sum += value;
        rows += 1;
        total += value;
        squares += 2 * group.count - 1;
        if group.sum > top { top = group.sum; }
    }
    print("rows ", rows, " groups ", groups.count, " total ", total, " top ", top, " squares ", squares);
    return true;
}

fn main() {
    if !aggregate() {
        print("error");
        exit(1);
    }
}
