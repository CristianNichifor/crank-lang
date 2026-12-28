// Streaming JSON validation over the bounded stdin buffer.
import os;
import std;

let ANY = 0;
let DOCUMENT = 1;
let NAME = 2;
let PORT = 3;
let WORKERS = 4;
let DEBUG = 5;
let TAGS = 6;
let LIMITS = 7;
let MEMORY = 8;
let TIMEOUT = 9;
let TAG = 10;

let names: const u8[:][11] = ["", "document", "name", "port", "workers", "debug",
                               "tags", "limits", "memory", "timeout", "tag"];
let expected: const u8[:][11] = ["", "an object", "a string", "an integer", "an integer",
                                  "true or false", "a list of strings", "an object",
                                  "an integer", "an integer", "a string"];
let maxima: i64[11] = [0, 0, 64, 65535, 256, 0, 8, 0, 1048576, 3600, 32];

fn digit(b: i64) -> bool { return b >= '0' && b <= '9'; }

fn validate(data: u8[:]) -> bool {
    var pos: i64 = 0;
    var line: i64 = 1;
    var start: i64 = 0;
    var count: i64 = 0;
    // One extra byte distinguishes an oversized key from a valid prefix.
    var key: u8[..257] = [];
    // Each distinct unknown key costs one problem. Known fields can occur
    // only in the root and its one recognized limits object.
    var seen: u8[..257][..108] = [];

    fn emit(at: i64, message: u8[:]) {
        var column: i64 = 1;
        for i in start..at {
            if (data[i] & 192) != 128 { column++; }
        }
        print(line, ":", column, ": ", message);
    }
    fn broken(at: i64, why: u8[:]) {
        if at == data.len { emit(at, "unexpected end of input"); }
        else { emit(at, why); }
        return false from validate;
    }
    fn report(at: i64, message: u8[:]) {
        if count == 100 {
            emit(at, "too many problems, giving up");
            return false from validate;
        }
        count++;
        emit(at, message);
    }
    fn wrong(at: i64, field: i64) {
        if field != ANY { report(at, str(names[field], " must be ", expected[field])); }
    }
    fn peek() -> i64 {
        if pos == data.len { return -1; }
        return data[pos];
    }
    fn space() {
        while pos < data.len {
            let b = data[pos];
            if b == '\n' {
                line++;
                start = pos + 1;
            } else if b != ' ' && b != '\t' && b != '\r' { break; }
            pos++;
        }
    }

    fn put(byte: i64) {
        if key.len < 257 { key.push(byte as u8); }
    }
    fn hex4(slash: i64) -> i64 {
        var code: i64 = 0;
        for i in 4 {
            let b = peek();
            code *= 16;
            if digit(b) { code += b - '0'; }
            else if b >= 'a' && b <= 'f' { code += b - 'a' + 10; }
            else if b >= 'A' && b <= 'F' { code += b - 'A' + 10; }
            else if b < 0 { broken(pos, ""); }
            else { broken(slash, "invalid \\u escape"); }
            pos++;
        }
        return code;
    }
    fn escape() {
        let slash = pos;
        pos++;
        let b = peek();
        if b < 0 { broken(pos, ""); }
        pos++;
        if b == '"' || b == '/' || b == '\\' { put(b); return; }
        if b == 'b' { put(8); return; }
        if b == 'f' { put(12); return; }
        if b == 'n' { put(10); return; }
        if b == 'r' { put(13); return; }
        if b == 't' { put(9); return; }
        if b != 'u' { broken(slash, "invalid escape"); }
        var code = hex4(slash);
        if code >= 0xd800 && code <= 0xdfff {
            if code >= 0xdc00 || pos + 2 > data.len || data[pos] != '\\' || data[pos + 1] != 'u' {
                broken(slash, "unpaired surrogate escape");
            }
            pos += 2;
            let low = hex4(pos - 2);
            if low < 0xdc00 || low > 0xdfff { broken(slash, "unpaired surrogate escape"); }
            code = 65536 + (code - 0xd800) * 1024 + low - 0xdc00;
        }
        if code < 128 { put(code); return; }
        if code < 2048 { put(192 | (code >> 6)); }
        else {
            if code < 65536 { put(224 | (code >> 12)); }
            else {
                put(240 | (code >> 18));
                put(128 | ((code >> 12) & 63));
            }
            put(128 | ((code >> 6) & 63));
        }
        put(128 | (code & 63));
    }
    fn utf8_width(b: u8) -> i64 {
        if b < 0xc2 || b > 0xf4 { return 0; }
        let n: i64 = if b < 0xe0 { 2 } else if b < 0xf0 { 3 } else { 4 };
        if pos + n > data.len { return 0; }
        let second = data[pos + 1];
        if (b == 0xe0 && second < 0xa0) || (b == 0xed && second > 0x9f) ||
           (b == 0xf0 && second < 0x90) || (b == 0xf4 && second > 0x8f) { return 0; }
        for i in 1..n {
            if (data[pos + i] & 192) != 128 { return 0; }
        }
        return n;
    }
    fn read_string() -> i64 {
        pos++;
        key.clear();
        var chars: i64 = 0;
        while pos < data.len {
            let b = data[pos];
            if b == '"' { pos++; return chars; }
            if b < 32 { broken(pos, "control character in string"); }
            if b == '\\' { escape(); }
            else if b < 128 { put(b); pos++; }
            else {
                let n = utf8_width(b);
                if n == 0 { broken(pos, "invalid UTF-8"); }
                for i in n { put(data[pos]); pos++; }
            }
            chars++;
        }
        broken(pos, "");
        return 0;
    }
    fn digits() {
        if !digit(peek()) { broken(pos, "invalid number"); }
        while digit(peek()) { pos++; }
    }
    fn number(field: i64) {
        let at = pos;
        let negative = peek() == '-';
        if negative { pos++; }
        if !digit(peek()) { broken(pos, "invalid number"); }
        var n: i64 = 0;
        if peek() == '0' { pos++; }
        else {
            while digit(peek()) {
                if n <= 1048576 { n = n * 10 + peek() - '0'; }
                pos++;
            }
        }
        var whole = true;
        if peek() == '.' { pos++; whole = false; digits(); }
        if peek() == 'e' || peek() == 'E' {
            pos++;
            whole = false;
            if peek() == '+' || peek() == '-' { pos++; }
            digits();
        }
        if !whole || (field != PORT && field != WORKERS && field != MEMORY && field != TIMEOUT) {
            wrong(at, field);
            return;
        }
        if negative { n = -n; }
        let low = if field == TIMEOUT { 0 } else { 1 };
        if n < low || n > maxima[field] {
            report(at, str(names[field], " must be between ", low, " and ", maxima[field]));
        }
    }
    fn word(text: u8[:]) {
        for b in text {
            if peek() != b { broken(pos, "unexpected character"); }
            pos++;
        }
    }
    fn key_problem(at: i64, why: u8[:]) {
        if pos - at <= 40 {
            let raw = data[at..pos];
            for b in raw {
                if b >= 128 { report(at, why); return; }
            }
            report(at, str(why, " ", raw));
        } else { report(at, why); }
    }
    fn member(shape: i64, mark: i64) -> i64 {
        let at = pos;
        if peek() != '"' { broken(pos, "expected a string key"); }
        read_string();
        if key.len > 256 {
            report(at, "key is longer than 256 bytes");
            return ANY;
        }
        for i in mark..seen.len {
            if seen[i] == key {
                key_problem(at, "duplicate field");
                return ANY;
            }
        }
        if shape == DOCUMENT {
            for i in NAME..LIMITS + 1 {
                if names[i] == key { seen.push(key); return i; }
            }
        } else if shape == LIMITS {
            for i in MEMORY..TIMEOUT + 1 {
                if names[i] == key { seen.push(key); return i; }
            }
        }
        key_problem(at, "unknown field");
        seen.push(key);
        return ANY;
    }
    fn missing(field: i64) {
        report(pos, str("missing required field \"", names[field], "\""));
    }
    recursive fn object(shape: i64, depth: i64) {
        if depth > 16 { broken(pos, "nesting is deeper than 16 levels"); }
        let mark = seen.len;
        var present: bool[11] = [false; 11];
        pos++;
        space();
        if peek() != '}' {
            loop {
                let field = member(shape, mark);
                present[field] = true;
                space();
                if peek() != ':' { broken(pos, "expected ':' after the key"); }
                pos++;
                value(field, depth);
                space();
                if peek() == '}' { break; }
                if peek() != ',' { broken(pos, "expected ',' or '}'"); }
                pos++;
                space();
            }
        }
        seen.resize(mark);
        if shape == DOCUMENT {
            if !present[NAME] { missing(NAME); }
            if !present[PORT] { missing(PORT); }
            if !present[LIMITS] { missing(LIMITS); }
        } else if shape == LIMITS && !present[MEMORY] { missing(MEMORY); }
        pos++;
    }
    recursive fn array(field: i64, depth: i64) {
        if depth > 16 { broken(pos, "nesting is deeper than 16 levels"); }
        let item = if field == TAGS { TAG } else { ANY };
        if item == ANY { wrong(pos, field); }
        pos++;
        space();
        if peek() == ']' { pos++; return; }
        var items: i64 = 0;
        loop {
            space();
            if item == TAG && items == maxima[TAGS] { report(pos, "tags may have at most 8 items"); }
            value(item, depth);
            items++;
            space();
            if peek() == ']' { pos++; return; }
            if peek() != ',' { broken(pos, "expected ',' or ']'"); }
            pos++;
        }
    }
    recursive fn value(field: i64, depth: i64) {
        space();
        let at = pos;
        let b = peek();
        if b == '{' {
            if field != DOCUMENT && field != LIMITS { wrong(at, field); }
            object(field, depth + 1);
        } else if b == '[' { array(field, depth + 1); }
        else if b == '"' {
            let length = read_string();
            if field != NAME && field != TAG { wrong(at, field); }
            else if length < 1 || length > maxima[field] {
                report(at, str(names[field], " must have 1 to ", maxima[field], " characters"));
            }
        } else if b == '-' || digit(b) { number(field); }
        else if b == 'n' { word("null"); wrong(at, field); }
        else if b == 't' || b == 'f' {
            if b == 't' { word("true"); } else { word("false"); }
            if field != DEBUG { wrong(at, field); }
        } else { broken(at, "unexpected character"); }
    }

    value(DOCUMENT, 0);
    space();
    if pos < data.len { broken(pos, "unexpected content after the document"); }
    return count == 0;
}

fn main() {
    var data: u8[>..] = [];
    read_stdin(data, 4194305);
    if data.len > 4194304 {
        write_stderr("config_check: input is larger than 4 MiB\n");
        exit(2);
    }
    if !validate(data) { flush_stdout(); exit(1); }
}
