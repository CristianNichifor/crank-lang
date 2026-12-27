import os;

// Match the C workload's bounded read and decimal round count.
fn read_rounds() -> i64 {
    var input: u8[>..] = [];
    if !read_stdin(input, 16) { return -1; }
    var end = input.len;
    if end == 0 { return -1; }
    if input[end - 1] == 10 { end -= 1; }
    if end == 0 || end > 9 { return -1; }

    var rounds: i64 = 0;
    for i in end {
        let byte = input[i];
        if byte < 48 || byte > 57 { return -1; }
        let digit: i64 = byte - 48;
        rounds = rounds * 10 + digit;
    }
    if rounds > 100000000 { return -1; }
    return rounds;
}

fn main() {
    let rounds = read_rounds();
    if rounds < 0 {
        print("error");
        exit(1);
    }

    var fnv64: u64 = 14695981039346656037;
    var fnv32: u32 = 2166136261;
    var mix64: u64 = 0;
    var mix32: u32 = 0;
    for i in rounds {
        let word64 = i as u64;
        let word32 = i as u32;
        fnv64 = (fnv64 ^ (word64 & 255)) * 1099511628211;
        fnv32 = (fnv32 ^ (word32 & 255)) * 16777619;

        let next64 = mix64 + word64 * 14029467366897019727;
        let next32 = mix32 + word32 * 2246822519;
        mix64 = ((next64 << 31) | (next64 >> 33)) * 11400714785074694791;
        mix32 = ((next32 << 13) | (next32 >> 19)) * 2654435761;
    }
    print(fnv64, " ", fnv32, " ", mix64, " ", mix32);
}
