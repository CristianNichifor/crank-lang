const std = @import("std");

const allocation_limit = 64 * 1024 * 1024;
const Allocator = std.mem.Allocator;
const Span = struct { start: usize, end: usize };
const Diagnostic = struct {
    kind: []const u8,
    span: Span,
};
const Assignment = struct {
    name: Span,
    contents: Span,
    decoded_length: usize,
};
const Line = union(enum) {
    ignored,
    section: Span,
    pair: Assignment,
    invalid: Diagnostic,
};
const Report = struct {
    entries: u64,
    section_bytes: u64 = 0,
    key_bytes: u64 = 0,
    value_bytes: u64 = 0,
    digest: u32 = 1,
};
const Result = union(enum) {
    ready: Report,
    invalid: Diagnostic,
};

const Entry = struct {
    section: []u8,
    key: []u8,
    value: []u8,

    fn init(allocator: Allocator, section: []const u8, key: []const u8, source: []const u8, length: usize) !Entry {
        const owned_section = try allocator.dupe(u8, section);
        errdefer allocator.free(owned_section);
        const owned_key = try allocator.dupe(u8, key);
        errdefer allocator.free(owned_key);
        const value = try allocator.alloc(u8, length);
        decodeValue(source, value);
        return .{ .section = owned_section, .key = owned_key, .value = value };
    }

    fn deinit(entry: Entry, allocator: Allocator) void {
        allocator.free(entry.value);
        allocator.free(entry.key);
        allocator.free(entry.section);
    }
};

const Entries = struct {
    storage: []Entry = &.{},
    len: usize = 0,

    fn items(self: Entries) []const Entry {
        return self.storage[0..self.len];
    }

    fn allocate(allocator: Allocator, capacity: usize) Allocator.Error![]Entry {
        if (capacity > allocation_limit / @sizeOf(Entry)) return error.OutOfMemory;
        return allocator.alloc(Entry, capacity);
    }

    fn append(self: *Entries, allocator: Allocator, entry: Entry) Allocator.Error!void {
        if (self.len == self.storage.len) {
            const capacity = self.storage.len;
            const needed = self.len + 1;
            const target = if (capacity >= 2 and capacity <= std.math.maxInt(usize) / 2)
                capacity * 2
            else
                needed;
            const fresh = allocate(allocator, target) catch |err|
                if (target != needed) try allocate(allocator, needed) else return err;
            @memcpy(fresh[0..self.len], self.items());
            allocator.free(self.storage);
            self.storage = fresh;
        }
        self.storage[self.len] = entry;
        self.len += 1;
    }

    fn deinit(self: Entries, allocator: Allocator) void {
        for (self.items()) |entry| entry.deinit(allocator);
        allocator.free(self.storage);
    }
};

const Input = struct {
    storage: []u8,
    len: usize,
};

fn readInput(reader: *std.Io.Reader, allocator: Allocator) (Allocator.Error || std.Io.Reader.ShortError)!Input {
    var storage: []u8 = &.{};
    errdefer allocator.free(storage);
    var used: usize = 0;
    while (true) {
        const capacity = if (storage.len == 0) 4096 else 2 * storage.len;
        if (capacity > allocation_limit) {
            var extra: [1]u8 = undefined;
            if (try reader.readSliceShort(&extra) != 0) return error.OutOfMemory;
            return .{ .storage = storage, .len = used };
        }
        const next = try allocator.alloc(u8, capacity);
        @memcpy(next[0..used], storage[0..used]);
        allocator.free(storage);
        storage = next;
        const count = try reader.readSliceShort(storage[used..]);
        used += count;
        if (used != storage.len) return .{ .storage = storage, .len = used };
    }
}

fn syntax(at: usize, end: usize) Diagnostic {
    return .{ .kind = "syntax", .span = .{ .start = at, .end = @min(at + 1, end) } };
}

fn skipSpace(data: []const u8, start: usize, end: usize) usize {
    var at = start;
    while (at < end and (data[at] == ' ' or data[at] == '\t')) at += 1;
    return at;
}

fn nameStart(b: u8) bool {
    return (b >= 'A' and b <= 'Z') or (b >= 'a' and b <= 'z') or b == '_';
}

fn nameByte(b: u8) bool {
    return nameStart(b) or (b >= '0' and b <= '9') or b == '-';
}

// Zero marks an invalid escape; no supported escape decodes to zero.
fn unescape(b: u8) u8 {
    return switch (b) {
        '"', '\\' => b,
        'n' => '\n',
        'r' => '\r',
        't' => '\t',
        else => 0,
    };
}

fn scanValue(data: []const u8, name: Span, start: usize, end: usize) Line {
    var cursor = start;
    var length: usize = 0;
    while (cursor < end) : (cursor += 1) {
        const b = data[cursor];
        if (b == '"') {
            const trailing = skipSpace(data, cursor + 1, end);
            if (trailing < end) return .{ .invalid = syntax(trailing, end) };
            return .{ .pair = .{
                .name = name,
                .contents = .{ .start = start, .end = cursor },
                .decoded_length = length,
            } };
        }
        if (b == '\\') {
            const escape = cursor;
            cursor += 1;
            if (cursor == end or unescape(data[cursor]) == 0) return .{ .invalid = .{
                .kind = "invalid-escape",
                .span = .{ .start = escape, .end = @min(cursor + 1, end) },
            } };
        } else if (b < 32 or b == 127) {
            return .{ .invalid = syntax(cursor, end) };
        }
        length += 1;
    }
    return .{ .invalid = syntax(end, end) };
}

fn scanLine(data: []const u8, start: usize, end: usize) Line {
    const first = skipSpace(data, start, end);
    if (first == end or data[first] == '#') return .ignored;
    const header = data[first] == '[';
    const name_at = if (header) skipSpace(data, first + 1, end) else first;
    if (name_at == end or !nameStart(data[name_at])) return .{ .invalid = syntax(name_at, end) };
    var after = name_at + 1;
    while (after < end and nameByte(data[after])) after += 1;
    const name: Span = .{ .start = name_at, .end = after };
    const separator = skipSpace(data, after, end);
    if (header) {
        if (separator == end or data[separator] != ']') return .{ .invalid = syntax(separator, end) };
        const trailing = skipSpace(data, separator + 1, end);
        if (trailing < end) return .{ .invalid = syntax(trailing, end) };
        return .{ .section = name };
    }
    if (separator == end or data[separator] != '=') return .{ .invalid = syntax(separator, end) };
    const quote = skipSpace(data, separator + 1, end);
    if (quote == end or data[quote] != '"') return .{ .invalid = syntax(quote, end) };
    return scanValue(data, name, quote + 1, end);
}

fn decodeValue(source: []const u8, dest: []u8) void {
    var run_start: usize = 0;
    var cursor: usize = 0;
    var written: usize = 0;
    while (cursor < source.len) {
        if (source[cursor] != '\\') {
            cursor += 1;
            continue;
        }
        const raw_bytes = cursor - run_start;
        @memcpy(dest[written..][0..raw_bytes], source[run_start..cursor]);
        written += raw_bytes;
        dest[written] = unescape(source[cursor + 1]);
        written += 1;
        cursor += 2;
        run_start = cursor;
    }
    @memcpy(dest[written..], source[run_start..]);
}

fn parse(data: []const u8, allocator: Allocator) Allocator.Error!Result {
    if (!std.unicode.utf8ValidateSlice(data)) return .{ .invalid = .{
        .kind = "invalid-utf8",
        .span = .{ .start = 0, .end = data.len },
    } };
    var entries: Entries = .{};
    defer entries.deinit(allocator);
    var section: []const u8 = &.{};
    var offset: usize = 0;
    while (offset < data.len) {
        const start = offset;
        while (offset < data.len and data[offset] != '\n' and data[offset] != '\r') offset += 1;
        const end = offset;
        if (offset < data.len) {
            if (data[offset] == '\r') {
                if (data.len - offset < 2 or data[offset + 1] != '\n') {
                    return .{ .invalid = syntax(offset, data.len) };
                }
                offset += 1;
            }
            offset += 1;
        }
        switch (scanLine(data, start, end)) {
            .ignored => {},
            .invalid => |problem| return .{ .invalid = problem },
            .section => |name| section = data[name.start..name.end],
            .pair => |pair| {
                const key = data[pair.name.start..pair.name.end];
                for (entries.items()) |prior| {
                    if (std.mem.eql(u8, prior.section, section) and std.mem.eql(u8, prior.key, key)) {
                        return .{ .invalid = .{ .kind = "duplicate-key", .span = pair.name } };
                    }
                }
                const entry = try Entry.init(allocator, section, key, data[pair.contents.start..pair.contents.end], pair.decoded_length);
                errdefer entry.deinit(allocator);
                try entries.append(allocator, entry);
            },
        }
    }
    return .{ .ready = summarize(entries.items()) };
}

fn fold(seed: u32, data: []const u8) u32 {
    var digest = seed;
    for (data) |b| digest = (digest * 257 + b) % 65521;
    return digest * 257 % 65521;
}

fn summarize(entries: []const Entry) Report {
    var report: Report = .{ .entries = entries.len };
    for (entries) |row| {
        report.section_bytes += row.section.len;
        report.key_bytes += row.key.len;
        report.value_bytes += row.value.len;
        report.digest = fold(fold(fold(report.digest, row.section), row.key), row.value);
    }
    return report;
}

fn run(init: std.process.Init) (Allocator.Error || std.Io.Reader.ShortError)!Result {
    var buffer: [4096]u8 = undefined;
    var stdin = std.Io.File.stdin().readerStreaming(init.io, &buffer);
    const input = try readInput(&stdin.interface, init.gpa);
    defer init.gpa.free(input.storage);
    return parse(input.storage[0..input.len], init.gpa);
}

pub fn main(init: std.process.Init) u8 {
    var buffer: [256]u8 = undefined;
    var stdout = std.Io.File.stdout().writerStreaming(init.io, &buffer);
    const out = &stdout.interface;
    const result = run(init) catch |err| {
        const message = switch (err) {
            error.OutOfMemory => "allocation failed",
            error.ReadFailed => "input read failed",
        };
        out.print("{s}\n", .{message}) catch {};
        out.flush() catch {};
        return 1;
    };
    const status: u8 = switch (result) {
        .ready => |report| success: {
            out.print("entries {d} section-bytes {d} key-bytes {d} value-bytes {d} digest {d}\n", .{
                report.entries, report.section_bytes, report.key_bytes, report.value_bytes, report.digest,
            }) catch {};
            break :success 0;
        },
        .invalid => |problem| failure: {
            out.print("error {s} bytes {d} {d}\n", .{ problem.kind, problem.span.start, problem.span.end }) catch {};
            break :failure 1;
        },
    };
    out.flush() catch {};
    return status;
}
