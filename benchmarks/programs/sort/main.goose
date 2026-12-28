import os;

let INPUT_LIMIT = 64 * 1024 * 1024;

fn reject() {
    print("error");
    exit(1);
}

// Stable counting sort on a single byte of each unsigned value.
fn radix_pass(source: const u32[:], target: u32[:], shift: i64) {
    var offsets: i64[256] = [0; 256];
    for value in source {
        offsets[(value >> shift) & 255] += 1;
    }
    var total: i64 = 0;
    for digit in 256 {
        let count = offsets[digit];
        offsets[digit] = total;
        total += count;
    }
    for value in source {
        let digit = (value >> shift) & 255;
        target[offsets[digit]] = value;
        offsets[digit] += 1;
    }
}

fn main() {
    var input: u8[>..] = [];
    read_stdin(input, INPUT_LIMIT + 1);
    if input.len > INPUT_LIMIT { reject(); }

    var values: u32[>..] = [];
    var pos: i64 = 0;
    while pos < input.len {
        let start = pos;
        var number: i64 = 0;
        while pos < input.len && input[pos] != 10 {
            let byte = input[pos];
            if byte < 48 || byte > 57 || pos - start == 10 { reject(); }
            number = number * 10 + (byte - 48);
            pos += 1;
        }
        if pos == start || number > 4294967295 { reject(); }
        values.push(number as u32);
        pos += 1;
    }

    var scratch: u32[>..] = [];
    scratch.resize(values.len, 0);
    radix_pass(values, scratch, 0);
    radix_pass(scratch, values, 8);
    radix_pass(values, scratch, 16);
    radix_pass(scratch, values, 24);

    var distinct: i64 = 0;
    var digest: i64 = 0;
    var low: u32 = 0;
    var high: u32 = 0;
    for i in values.len {
        let value = values[i];
        if i == 0 { low = value; }
        if i == 0 || value != high {
            distinct += 1;
            digest = (digest * 31 + value) % 1000000007;
            high = value;
        }
    }
    print("count ", values.len, " distinct ", distinct, " min ", low, " max ", high, " digest ", digest);
}
