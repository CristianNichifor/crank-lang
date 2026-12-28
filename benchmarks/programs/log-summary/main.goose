import os;
import dictionary;

struct Stats {
    order: i64,
    count: u64 = 0,
    errors: u64 = 0,
    total: u64 = 0,
    longest: u64 = 0,
}

struct Problem { line: i64, reason: const u8[:] }
struct Summary {
    width: i64 = 7,
    malformed: i64 = 0,
    first: Problem[..5] = [],
    services: dictionary<u8[..64], Stats> = dictionary<u8[..64], Stats> {},
}

fn problem(s: Summary&, line: i64, reason: const u8[:]) {
    if s.first.len < 5 { s.first.push(Problem { line, reason }); }
    s.malformed += 1;
}

fn blank(c: u8) -> bool { c == 32 || c == 9 || c == 13 }

fn field(data: const u8[:], at: i64&) -> const u8[:] {
    let start = at;
    while at < data.len && !blank(data[at]) { at += 1; }
    let end = at;
    while at < data.len && blank(data[at]) { at += 1; }
    return data[start..end];
}

fn timestamp(text: const u8[:]) -> bool {
    let shape = "0000-00-00T00:00:00Z";
    if text.len != shape.len { return false; }
    for i in shape.len {
        if shape[i] == '0' {
            if text[i] < '0' || text[i] > '9' { return false; }
        } else if shape[i] != text[i] { return false; }
    }
    return true;
}

fn entry(s: Summary&, number: i64, data: const u8[:]) {
    var at = 0;
    while at < data.len && blank(data[at]) { at += 1; }
    if at == data.len { return; }
    if !timestamp(field(data, at)) {
        problem(s, number, "time is not YYYY-MM-DDTHH:MM:SSZ");
        return;
    }
    let level = field(data, at);
    let failed = level == "ERROR";
    if !failed && level != "DEBUG" && level != "INFO" && level != "WARN" {
        problem(s, number, "level is not DEBUG, INFO, WARN or ERROR");
        return;
    }
    let name = field(data, at);
    let bad_name = "service is not 1 to 64 printable characters";
    if name.len == 0 || name.len > 64 {
        problem(s, number, bad_name);
        return;
    }
    for c in name {
        if c <= 32 || c > 126 {
            problem(s, number, bad_name);
            return;
        }
    }

    let duration = field(data, at);
    if duration.len == 0 {
        problem(s, number, "duration is missing");
        return;
    }
    let negative = duration[0] == '-';
    var start = 0;
    if negative || duration[0] == '+' { start = 1; }
    if start == duration.len {
        problem(s, number, "duration: bad character");
        return;
    }
    var millis: u64 = 0;
    for i in start..duration.len {
        let c = duration[i];
        if c < '0' || c > '9' {
            problem(s, number, "duration: bad character");
            return;
        }
        // Keep checking digits after overflow for the first syntax error.
        if millis <= 4294967295 { millis = millis * 10 + (c - '0'); }
    }
    if millis > 4294967295 || (negative && millis != 0) {
        problem(s, number, "duration: value out of range");
        return;
    }
    if at == data.len {
        problem(s, number, "message is missing");
        return;
    }

    var key: u8[..64] = [];
    key.append(name);
    if key.len > s.width { s.width = key.len; }
    let order = s.services.count;
    let stats: Stats& = s.services.get_or_insert(key, Stats { order });
    stats.count += 1;
    if failed { stats.errors += 1; }
    stats.total += millis;
    if millis > stats.longest { stats.longest = millis; }
}

fn summarise(s: Summary&, path: const u8[:]) {
    var chunk: u8[>..] = [];
    var partial: u8[..65536] = [];
    var offset = 0;
    var number = 1;
    var skipping = false;
    loop {
        chunk.clear();
        chunk.append(partial);
        partial.clear();
        let room = 65536 - chunk.len;
        let before = chunk.len;
        if arg_count() == 1 {
            read_stdin(chunk, room);
        } else {
            if read_file(path, offset, room, chunk) < 0 {
                write_stderr("log_summary: input read failed\n");
                exit(1);
            }
        }
        if chunk.len == before {
            if skipping { problem(s, number, "line too long"); }
            else { entry(s, number, chunk); }
            return;
        }
        offset += chunk.len - before;
        var start = 0;
        for i in before..chunk.len {
            if chunk[i] == 10 {
                if skipping { problem(s, number, "line too long"); }
                else { entry(s, number, chunk[start..i]); }
                skipping = false;
                number += 1;
                start = i + 1;
            }
        }
        if chunk.len - start == 65536 { skipping = true; }
        if !skipping { partial.append(chunk[start..]); }
    }
}

struct Row { name: u8[..64], stats: Stats }

fn report(s: Summary&) {
    var rows: Row[>..] = [];
    s.services.each() { name, stats => rows.push(Row { name, stats }); };
    rows.sort() { a, b =>
        a.stats.count > b.stats.count || (a.stats.count == b.stats.count && a.stats.order < b.stats.order)
    };

    var line: u8[..160] = [];
    line.append("service");
    while line.len < s.width { line.push(' '); }
    line.append("     count    errors       mean ms      max ms\n");
    write_stdout(line);
    for row in rows {
        line.clear();
        line.append(row.name);
        while line.len < s.width { line.push(' '); }
        let stats = row.stats;
        let mean = (stats.total * 10 + stats.count / 2) / stats.count;
        format_uint(line, stats.count, 10, 10);
        format_uint(line, stats.errors, 10, 10);
        format_uint(line, mean / 10, 10, 12);
        line.push('.');
        format_uint(line, mean % 10);
        format_uint(line, stats.longest, 10, 12);
        line.push(10);
        write_stdout(line);
    }
    print("malformed lines: ", s.malformed);
    for p in s.first { print("  line ", p.line, ": ", p.reason); }
}

fn main() {
    if arg_count() > 2 {
        write_stderr("log_summary: usage: log_summary [FILE]\n");
        exit(1);
    }
    var path: u8[>..] = [];
    if arg_count() == 2 { arg(1, path); }
    var summary = Summary {};
    summarise(summary, path);
    report(summary);
}
