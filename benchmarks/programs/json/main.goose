import os;

// The benchmark accepts printable ASCII strings with simple escapes and
// integers of at most 18 digits. Collect statistics without building a tree.
struct Stats {
    text: const u8[:],
    pos: i64 = 0,
    objects: i64 = 0,
    arrays: i64 = 0,
    strings: i64 = 0,
    chars: i64 = 0,
    numbers: i64 = 0,
    sum: i64 = 0,
    literals: i64 = 0,
    depth: i64 = 0
}

fn skip_space(s: Stats&) {
    var pos = s.pos;
    while pos < s.text.len {
        let c = s.text[pos];
        if c != ' ' && c != '\t' && c != '\n' && c != '\r' { break; }
        pos++;
    }
    s.pos = pos;
}

fn take(s: Stats&, c: u8) -> bool {
    if s.pos >= s.text.len || s.text[s.pos] != c { return false; }
    s.pos++;
    return true;
}

fn quoted(s: Stats&) -> bool {
    var pos = s.pos + 1;
    var count = 0;
    while pos < s.text.len {
        let c = s.text[pos];
        pos++;
        if c == '"' {
            s.pos = pos;
            s.strings++;
            s.chars += count;
            return true;
        }
        if c == '\\' {
            if pos == s.text.len { return false; }
            let e = s.text[pos];
            if e != '"' && e != '\\' && e != '/' && e != 'b' && e != 'f' &&
               e != 'n' && e != 'r' && e != 't' { return false; }
            pos++;
        } else if c < 32 || c > 126 {
            return false;
        }
        count++;
    }
    return false;
}

fn number(s: Stats&) -> bool {
    let negative = take(s, '-');
    var n: i64 = 0;
    if !take(s, '0') {
        var pos = s.pos;
        while pos < s.text.len {
            let c = s.text[pos];
            if c < '0' || c > '9' { break; }
            if pos - s.pos == 18 { return false; }
            n = n * 10 + (c - '0');
            pos++;
        }
        if pos == s.pos { return false; }
        s.pos = pos;
    }
    // Check each partial sum, even if a later term would cancel it.
    if negative {
        if s.sum < -9223372036854775807 - 1 + n { return false; }
        s.sum -= n;
    } else {
        if s.sum > 9223372036854775807 - n { return false; }
        s.sum += n;
    }
    s.numbers++;
    return true;
}

fn literal(s: Stats&, word: const u8[:]) -> bool {
    if s.text.len - s.pos < word.len { return false; }
    for i in word.len {
        if s.text[s.pos + i] != word[i] { return false; }
    }
    s.pos += word.len;
    s.literals++;
    return true;
}

recursive fn value(s: Stats&, depth: i64) -> bool {
    if s.pos == s.text.len { return false; }
    let c = s.text[s.pos];
    if c == '"' { return quoted(s); }
    if c == '-' || (c >= '0' && c <= '9') { return number(s); }
    if c == 't' { return literal(s, "true"); }
    if c == 'f' { return literal(s, "false"); }
    if c == 'n' { return literal(s, "null"); }

    if depth == 64 || (c != '{' && c != '[') { return false; }
    let object = c == '{';
    let close: u8 = if object { '}' } else { ']' };
    if object { s.objects++; } else { s.arrays++; }
    if depth + 1 > s.depth { s.depth = depth + 1; }
    s.pos++;
    skip_space(s);
    if take(s, close) { return true; }
    loop {
        if object {
            if s.pos == s.text.len || s.text[s.pos] != '"' || !quoted(s) { return false; }
            skip_space(s);
            if !take(s, ':') { return false; }
            skip_space(s);
        }
        if !value(s, depth + 1) { return false; }
        skip_space(s);
        if take(s, close) { return true; }
        if !take(s, ',') { return false; }
        skip_space(s);
    }
}

fn main() {
    let limit = 64 * 1024 * 1024;
    var input: u8[>..] = [];
    if !read_stdin(input, limit + 1) || input.len > limit {
        print("error");
        exit(1);
    }
    var s = Stats { text: input, .. };
    skip_space(s);
    let valid = value(s, 0);
    skip_space(s);
    if !valid || s.pos != input.len {
        print("error");
        exit(1);
    }
    print("objects ", s.objects, " arrays ", s.arrays, " strings ", s.strings,
          " chars ", s.chars, " numbers ", s.numbers, " sum ", s.sum,
          " literals ", s.literals, " depth ", s.depth);
}
