// Linux x86-64. Goose's os module lacks exclusive creation, pread and
// fsync. Bind the file operations directly, keeping the store in Goose.
import os;
import std;
import dictionary;
import binary;
import ffi;

extern "libc.so.6" {
    fn open_at(dir: i32, name: const u8&, flags: i32, mode: u32) -> i32 = "openat";
    fn unlink_at(dir: i32, name: const u8&, flags: i32) -> i32 = "unlinkat";
    fn rename_at(dir: i32, old: const u8&, dest: i32, name: const u8&) -> i32 = "renameat";
    fn close_fd(fd: i32) -> i32 = "close";
    fn sync_fd(fd: i32) -> i32 = "fsync";
    fn set_mode(fd: i32, mode: u32) -> i32 = "fchmod";
    fn file_info(fd: i32, data: u8&) -> i32 = "fstat";
    fn read_at(fd: i32, data: u8&, size: i64, pos: i64) -> i64 = "pread";
    fn read_fd(fd: i32, data: u8&, size: i64) -> i64 = "read";
    fn write_fd(fd: i32, data: const u8&, size: i64) -> i64 = "write";
    fn errno_ptr() -> u64 = "__errno_location";
}

const magic = "crank-kv 1\n";
const usage = "usage: kv FILE get KEY | set KEY VALUE | delete KEY | list | compact | batch";
const bad_key = "a key is 1 to 255 bytes of UTF-8 without spaces and control characters";
const bad_line = "a line is: get KEY, set KEY VALUE or delete KEY";
const missing = "no such key";
const damaged = "the store is damaged; nothing was changed";
const read_failed = "input read failed";
const write_failed = "file write failed";
const sync_failed = "file sync failed";
const open_failed = "file open failed";
const exclusive: i32 = 1 | 64 | 128 | 131072; // WRONLY | CREAT | EXCL | NOFOLLOW

fn last_error() -> u32 {
    let code = ffi::bytes(errno_ptr(), 4);
    return binary::u32le(code, 0);
}

fn cause(code: u32, fallback: const u8[:]) -> const u8[:] {
    if code == 2 { return "no such file or directory"; }
    if code == 1 || code == 13 || code == 30 { return "permission denied"; }
    if code == 17 { return "file already exists"; }
    if code == 20 { return "path is not a directory"; }
    if code == 21 { return "path is a directory"; }
    if code == 40 { return "path crosses a symbolic link"; }
    return fallback;
}

fn write_all(fd: i32, data: const u8[:]) -> bool {
    var at = 0;
    while at < data.len {
        let n = write_fd(fd, data[at], data.len - at);
        if n < 0 && last_error() == 4 { continue; }
        if n <= 0 { return false; }
        at += n;
    }
    return true;
}

fn fill(fd: i32, data: u8[:], pos: i64) -> i64 {
    var at = 0;
    while at < data.len {
        let n = read_at(fd, data[at], data.len - at, pos + at);
        if n < 0 && last_error() == 4 { continue; }
        if n < 0 { return -1; }
        if n == 0 { break; }
        at += n;
    }
    return at;
}

// Publish a synced image in the same directory without releasing the lock.
fn replace_store(dir: i32, name: u8[:], image: const u8[:], old: i32) -> const u8[:] {
    var mode: u32 = 438;
    if old >= 0 {
        // Linux x86-64 struct stat has st_mode at byte 24.
        var info: u8[144] = [0; 144];
        if file_info(old, info[0]) != 0 { return cause(last_error(), open_failed); }
        mode = binary::u32le(info, 24) & 4095;
    }
    var number = 0;
    loop {
        var temp: u8[>..] = [];
        temp.append(".crank-");
        format_int(temp, number, 16, 8, '0');
        temp.append(".tmp");
        temp.push(0);
        let fd = open_at(dir, temp[0], exclusive, mode);
        if fd < 0 {
            let code = last_error();
            if code == 17 { number++; continue; }
            return cause(code, open_failed);
        }
        var published = false;
        defer { if !published { unlink_at(dir, temp[0], 0); } }
        var why: const u8[:] = "";
        if old >= 0 && set_mode(fd, mode) != 0 { why = cause(last_error(), open_failed); }
        else if !write_all(fd, image) { why = write_failed; }
        else if sync_fd(fd) != 0 { why = sync_failed; }
        if close_fd(fd) != 0 && why.len == 0 { return "file close failed"; }
        if why.len > 0 { return why; }
        if rename_at(dir, temp[0], dir, name[0]) != 0 { return cause(last_error(), "rename failed"); }
        published = true;
        if sync_fd(dir) != 0 { return sync_failed; }
        return "";
    }
}

var crc_table: u32[256] = [0; 256];

fn init_crc() {
    for i in 256 {
        var c = i as u32;
        for j in 8 {
            if (c & 1) != 0 { c = (c >> 1) ^ 0xedb88320; }
            else { c = c >> 1; }
        }
        crc_table[i] = c;
    }
}

fn crc(data: const u8[:]) -> u32 {
    var c: u32 = 0xffffffff;
    for b in data { c = (c >> 8) ^ crc_table[(c ^ b) & 255]; }
    return c ^ 0xffffffff;
}

fn put_word(data: u8[:], at: i64, v: u32) {
    for i in 4 { data[at + i] = (v >> (8 * i)) as! u8; }
}

struct Place { pos: i64, length: i64 }
var places = dictionary<u8[:], Place> {};
var names: u8[>..] = [];
var whole = 0;
var unfinished = false;
var held: u8[>..<] = [];
var output: u8[>..<] = [];
var absent = false;

// Only keys and positions outlive the scan window. Copy keys to a
// grow-only arena so dictionary entries stay valid across refills.
fn remember(key: u8[:], p: Place) {
    let start = names.len;
    names.append(key);
    places.insert(names[start..], p);
}

fn scan(fd: i32) -> const u8[:] {
    places.clear();
    unfinished = false;
    var buf: u8[>..] = [];
    buf.resize(1179648, 0);
    var size = fill(fd, buf, 0);
    if size < 0 { return read_failed; }
    if size < magic.len || buf[..magic.len] != magic { return "this file is not a store"; }
    whole = magic.len;
    var at = whole;
    while at < size {
        if size == buf.len && size - at < 16 && at > 0 {
            size = fill(fd, buf, whole);
            if size < 0 { return read_failed; }
            at = 0;
        }
        if size - at < 16 { unfinished = true; break; }
        let first = binary::u32le(buf, at + 4);
        let k = (first & 0x7fffffff) as i64;
        let v = binary::u32le(buf, at + 8) as i64;
        let body = at + 16;
        let stop = body + k + v;
        if k == 0 || k > 255 || v > 1048576 || crc(buf[at + 4..body]) != binary::u32le(buf, at) {
            var pos = whole;
            loop {
                for b in buf[at..size] { if b != 0 { return damaged; } }
                if size < buf.len { break; }
                pos += size - at;
                size = fill(fd, buf, pos);
                if size < 0 { return read_failed; }
                at = 0;
            }
            unfinished = true;
            break;
        }
        if stop > size {
            if size < buf.len { unfinished = true; break; }
            size = fill(fd, buf, whole);
            if size < 0 { return read_failed; }
            at = 0;
            continue;
        }
        if crc(buf[body..stop]) != binary::u32le(buf, at + 12) { return damaged; }
        let key = buf[body..body + k];
        if (first & 0x80000000) != 0 { places.remove(key); }
        else { remember(key, Place { whole, v }); }
        whole += stop - at;
        at = stop;
        if at == size && size == buf.len {
            size = fill(fd, buf, whole);
            if size < 0 { return read_failed; }
            at = 0;
        }
    }
    return "";
}

fn flush_records(end: i32) -> bool {
    if !write_all(end, held) { return false; }
    whole += held.len;
    held.resize(0);
    return true;
}

fn show() -> bool {
    if !write_all(1, output) { return false; }
    output.resize(0);
    return true;
}

fn finish(end: i32) -> const u8[:] {
    if !flush_records(end) { return write_failed; }
    if sync_fd(end) != 0 { return sync_failed; }
    if !show() { return write_failed; }
    return "";
}

fn apply(fd: i32, end: i32, verb: u8[:], key: u8[:], value: u8[:]) -> const u8[:] {
    if verb == "get" {
        let slot = dict_probe(places, key);
        if slot < 0 { return missing; }
        let p = places.slots[slot].val;
        let offset = p.pos + 16 + key.len;
        if p.pos >= whole {
            output.append(held[offset - whole..offset - whole + p.length]);
        } else {
            let at = output.len;
            output.resize(at + p.length, 0);
            if fill(fd, output[at..], offset) != p.length {
                output.resize(at);
                return read_failed;
            }
        }
        output.push(10);
        return "";
    }
    let deleted = verb == "delete";
    if deleted && !places.contains(key) { return missing; }
    let start = held.len;
    let pos = whole + start;
    if pos + 16 + key.len + value.len > 67108864 {
        return "a store has at most 64 MiB; compact it or delete some keys";
    }
    held.resize(start + 16, 0);
    held.append(key);
    held.append(value);
    var first = key.len as u32;
    if deleted { first |= 0x80000000; }
    put_word(held, start + 4, first);
    put_word(held, start + 8, value.len as u32);
    let sum = crc(held[start + 16..]);
    put_word(held, start + 12, sum);
    let check = crc(held[start + 4..start + 16]);
    put_word(held, start, check);
    if deleted { places.remove(key); }
    else { remember(key, Place { pos, value.len }); }
    if held.len >= 65536 && !flush_records(end) { return write_failed; }
    return "";
}

fn valid_utf8(text: u8[:]) -> bool {
    var i = 0;
    while i < text.len {
        let c = text[i];
        i++;
        if c < 128 { continue; }
        if c < 194 || c > 244 || i == text.len { return false; }
        let next = text[i];
        if (c == 224 && next < 160) || (c == 237 && next >= 160) ||
           (c == 240 && next < 144) || (c == 244 && next >= 144) { return false; }
        var count = 1;
        if c >= 240 { count = 3; } else if c >= 224 { count = 2; }
        if i + count > text.len { return false; }
        for b in text[i..i + count] { if b < 128 || b > 191 { return false; } }
        i += count;
    }
    return true;
}

fn validate(key: u8[:], value: u8[:]) -> const u8[:] {
    if key.len == 0 || key.len > 255 || !valid_utf8(key) { return bad_key; }
    for b in key { if b <= 32 || b == 127 { return bad_key; } }
    if value.len > 1048576 { return "a value is at most 1048576 bytes"; }
    return "";
}

fn run_line(fd: i32, end: i32, line: u8[:]) -> const u8[:] {
    var cut = 0;
    while cut < line.len && line[cut] != 32 { cut++; }
    if cut == line.len { return bad_line; }
    let verb = line[..cut];
    let begin = cut + 1;
    var stop = line.len;
    var val = line.len;
    if verb == "set" {
        stop = begin;
        while stop < line.len && line[stop] != 32 { stop++; }
        if stop == line.len { return bad_line; }
        val = stop + 1;
    } else if verb != "get" && verb != "delete" { return bad_line; }
    let key = line[begin..stop];
    let value = line[val..];
    let why = validate(key, value);
    if why.len > 0 { return why; }
    return apply(fd, end, verb, key, value);
}

fn batch(fd: i32, end: i32, input: u8[:]) -> const u8[:] {
    var number = 0;
    var start = 0;
    while start < input.len {
        number++;
        var stop = start;
        while stop < input.len && input[stop] != 10 { stop++; }
        let why = run_line(fd, end, input[start..stop]);
        if why == write_failed { return why; }
        if why.len > 0 {
            if why != missing {
                let later = finish(end);
                if later.len > 0 { return later; }
            }
            write_stderr(str("kv: line ", number, ": ", why, "\n"));
            if why != missing { return "the batch stopped there; what came before that line is kept"; }
            absent = true;
        }
        if output.len >= 65536 && !show() { return write_failed; }
        start = stop + 1;
    }
    return finish(end);
}

struct Row { key: u8[:], place: Place }

fn ordered(fd: i32, dir: i32, name: u8[:], compact: bool) -> const u8[:] {
    var rows: Row[>..] = [];
    places.each() { k, v => rows.push(Row { k, v }); };
    sort(rows) { a, b => compare(a.key, b.key) < 0 };
    if compact {
        var image: u8[>..] = [];
        image.append(magic);
        var total = magic.len;
        for row in rows { total += 16 + row.key.len + row.place.length; }
        while image.len < total { image.push(0); }
        var at = magic.len;
        for row in rows {
            let size = 16 + row.key.len + row.place.length;
            if fill(fd, image[at..at + size], row.place.pos) != size { return read_failed; }
            at += size;
        }
        return replace_store(dir, name, image, fd);
    }
    for row in rows {
        output.append(row.key);
        output.push(10);
        if output.len >= 65536 && !show() { return write_failed; }
    }
    if !show() { return write_failed; }
    return "";
}

fn execute(dir: i32, name: u8[:], verb: u8[:], key: u8[:], value: u8[:]) -> const u8[:] {
    let writing = verb != "list" && verb != "get";
    var lock: u8[>..] = [];
    if writing {
        lock.append(name[..name.len - 1]);
        lock.append(".lock");
        lock.push(0);
        let marker = open_at(dir, lock[0], exclusive, 438);
        if marker < 0 {
            let code = last_error();
            if code == 17 { return "another kv is writing to this store, or one was stopped; delete the .lock file if none is running"; }
            return cause(code, open_failed);
        }
        close_fd(marker);
    }
    defer { if writing { unlink_at(dir, lock[0], 0); } }
    loop {
        let fd = open_at(dir, name[0], 131072, 0);
        if fd < 0 {
            let code = last_error();
            if code != 2 || (verb != "set" && verb != "batch") { return cause(code, open_failed); }
            let why = replace_store(dir, name, magic, -1);
            if why.len > 0 { return why; }
            continue;
        }
        defer close_fd(fd);
        let problem = scan(fd);
        if problem.len > 0 { return problem; }
        if writing && unfinished {
            var image: u8[>..] = [];
            image.resize(whole, 0);
            if fill(fd, image, 0) != whole { return read_failed; }
            let why = replace_store(dir, name, image, fd);
            if why.len > 0 { return why; }
            write_stderr("kv: dropped an unfinished write at the end of the store\n");
            continue;
        }
        if verb == "compact" || verb == "list" { return ordered(fd, dir, name, verb == "compact"); }
        if verb == "get" {
            let why = apply(fd, -1, verb, key, value);
            if why.len > 0 { return why; }
            if !show() { return write_failed; }
            return "";
        }
        if verb == "delete" && !places.contains(key) { return missing; }
        var input: u8[>..] = [];
        if verb == "batch" {
            var chunk: u8[65536] = [0; 65536];
            loop {
                let n = read_fd(0, chunk[0], chunk.len);
                if n < 0 && last_error() == 4 { continue; }
                if n < 0 { return read_failed; }
                if n == 0 { break; }
                input.append(chunk[..n]);
            }
        }
        let end = open_at(dir, name[0], 1 | 64 | 1024 | 131072, 438);
        if end < 0 { return cause(last_error(), open_failed); }
        defer close_fd(end);
        if verb == "batch" { return batch(fd, end, input); }
        let why = apply(fd, end, verb, key, value);
        if why.len > 0 { return why; }
        return finish(end);
    }
}

fn run() -> const u8[:] {
    var argv: u8[:][>..] = [];
    var text: u8[>..] = [];
    for i in arg_count() {
        let at = text.len;
        arg(i, text);
        argv.push(text[at..]);
    }
    if argv.len < 3 { return usage; }
    let path = argv[1];
    let verb = argv[2];
    var key = path[..0];
    var value = path[..0];
    if argv.len == 3 && (verb == "list" || verb == "compact" || verb == "batch") {
        // No key.
    } else {
        if argv.len == 5 && verb == "set" { value = argv[4]; }
        else if argv.len != 4 || (verb != "delete" && verb != "get") { return usage; }
        key = argv[3];
        let why = validate(key, value);
        if why.len > 0 { return why; }
    }
    if path.len > 0 && path[0] == 47 { return "path escapes directory"; }
    if !valid_utf8(path) { return "invalid path segment"; }
    let parts = split(path, '/');
    for part in parts {
        if part == ".." { return "path escapes directory"; }
        if part.len == 0 || part == "." { return "invalid path segment"; }
        for b in part { if b < 32 || b == 127 || b == 92 || b == 58 { return "invalid path segment"; } }
    }
    init_crc();
    var dot: u8[2] = [46, 0];
    var dir = open_at(-100, dot[0], 65536, 0);
    if dir < 0 { return cause(last_error(), open_failed); }
    defer { close_fd(dir); }
    for i in parts.len {
        var name: u8[>..] = [];
        name.append(parts[i]);
        name.push(0);
        if i + 1 == parts.len { return execute(dir, name, verb, key, value); }
        let next = open_at(dir, name[0], 65536 | 131072, 0);
        if next < 0 { return cause(last_error(), open_failed); }
        close_fd(dir);
        dir = next;
    }
    return "invalid path segment";
}

fn main() {
    let why = run();
    if why.len > 0 {
        write_stderr(str("kv: ", why, "\n"));
        if why == missing { exit(1); }
        exit(2);
    }
    if absent { exit(1); }
}
