// Stdin and text diagnostics for the applications/config_check benchmark.
// Preserve source order, including schema errors before a final syntax error.
const std = @import("std");

const input_limit = 4 * 1024 * 1024;
const CheckError = error{ Stopped, OutOfMemory, WriteFailed };
const Kind = enum { any, document, limits, text, whole, flag, tags };
const Field = struct {
    name: []const u8,
    kind: Kind,
    low: i64 = 0,
    high: i64 = 0,
    required: bool = false,
};
const ignored = Field{ .name = "", .kind = .any };
const document = Field{ .name = "document", .kind = .document };
const tag = Field{ .name = "tag", .kind = .text, .low = 1, .high = 32 };
const root_fields = [_]Field{
    .{ .name = "name", .kind = .text, .low = 1, .high = 64, .required = true },
    .{ .name = "port", .kind = .whole, .low = 1, .high = 65535, .required = true },
    .{ .name = "workers", .kind = .whole, .low = 1, .high = 256 },
    .{ .name = "debug", .kind = .flag },
    .{ .name = "tags", .kind = .tags, .high = 8 },
    .{ .name = "limits", .kind = .limits, .required = true },
};
const limit_fields = [_]Field{
    .{ .name = "memory", .kind = .whole, .low = 1, .high = 1048576, .required = true },
    .{ .name = "timeout", .kind = .whole, .high = 3600 },
};

const Key = struct {
    bytes: [256]u8 = undefined,
    len: usize = 0,

    fn append(self: *Key, bytes: []const u8) void {
        const end = self.len + bytes.len;
        if (end <= self.bytes.len) @memcpy(self.bytes[self.len..end], bytes);
        self.len = end;
    }
};

fn plain(raw: []const u8) bool {
    if (raw.len > 40) return false;
    for (raw) |byte| {
        if (!std.ascii.isAscii(byte)) return false;
    }
    return true;
}

const Checker = struct {
    data: []const u8,
    gpa: std.mem.Allocator,
    out: *std.Io.Writer,
    pos: usize = 0,
    problems: usize = 0,
    line: usize = 1,
    column: usize = 1,
    located: usize = 0,

    fn location(self: *Checker, at: usize) CheckError!void {
        // Diagnostic offsets never decrease. Count each UTF-8 lead byte once.
        for (self.data[self.located..at]) |b| {
            if (b == '\n') {
                self.line += 1;
                self.column = 1;
            } else if (b & 0xc0 != 0x80) self.column += 1;
        }
        self.located = at;
        self.problems += 1;
        try self.out.print("{d}:{d}: ", .{ self.line, self.column });
    }

    fn stop(self: *Checker, at: usize, why: []const u8) CheckError {
        self.location(at) catch |err| return err;
        self.out.print("{s}\n", .{why}) catch return error.WriteFailed;
        return error.Stopped;
    }

    fn report(self: *Checker, at: usize, comptime fmt: []const u8, args: anytype) CheckError!void {
        if (self.problems == 100) return self.stop(at, "too many problems, giving up");
        try self.location(at);
        try self.out.print(fmt ++ "\n", args);
    }

    fn wrong(self: *Checker, at: usize, field: Field) CheckError!void {
        const expected: []const u8 = switch (field.kind) {
            .any => return,
            .document, .limits => "an object",
            .text => "a string",
            .whole => "an integer",
            .flag => "true or false",
            .tags => "a list of strings",
        };
        try self.report(at, "{s} must be {s}", .{ field.name, expected });
    }

    fn space(self: *Checker) void {
        var i = self.pos;
        while (i < self.data.len) : (i += 1) {
            switch (self.data[i]) {
                ' ', '\t', '\n', '\r' => {},
                else => break,
            }
        }
        self.pos = i;
    }

    fn peek(self: *Checker) CheckError!u8 {
        if (self.pos == self.data.len) return self.stop(self.pos, "unexpected end of input");
        return self.data[self.pos];
    }

    fn take(self: *Checker, b: u8) bool {
        if (self.pos == self.data.len or self.data[self.pos] != b) return false;
        self.pos += 1;
        return true;
    }

    fn hex4(self: *Checker, slash: usize) CheckError!u21 {
        var code: u21 = 0;
        for (0..4) |_| {
            const b = try self.peek();
            const digit = switch (b) {
                '0'...'9' => b - '0',
                'A'...'F' => b - 'A' + 10,
                'a'...'f' => b - 'a' + 10,
                else => return self.stop(slash, "invalid \\u escape"),
            };
            code = code * 16 + digit;
            self.pos += 1;
        }
        return code;
    }

    fn escape(self: *Checker) CheckError!u21 {
        const slash = self.pos;
        self.pos += 1;
        const b = try self.peek();
        self.pos += 1;
        switch (b) {
            '"', '\\', '/' => return b,
            'n' => return '\n',
            'r' => return '\r',
            't' => return '\t',
            'b' => return 8,
            'f' => return 12,
            'u' => {},
            else => return self.stop(slash, "invalid escape"),
        }
        const high = try self.hex4(slash);
        if (high < 0xd800 or high > 0xdfff) return high;
        const unpaired = "unpaired surrogate escape";
        if (high >= 0xdc00 or !self.take('\\') or !self.take('u')) return self.stop(slash, unpaired);
        const low = try self.hex4(self.pos - 2);
        if (low < 0xdc00 or low > 0xdfff) return self.stop(slash, unpaired);
        return 0x10000 + (high - 0xd800) * 1024 + (low - 0xdc00);
    }

    fn string(self: *Checker, key: ?*Key) CheckError!usize {
        self.pos += 1;
        var chars: usize = 0;
        while (true) : (chars += 1) {
            const b = try self.peek();
            if (b == '"') {
                self.pos += 1;
                return chars;
            }
            if (b < 32) return self.stop(self.pos, "control character in string");
            if (b == '\\') {
                const code = try self.escape();
                if (key) |k| {
                    var bytes: [4]u8 = undefined;
                    const size = std.unicode.utf8Encode(code, &bytes) catch unreachable;
                    k.append(bytes[0..size]);
                }
            } else {
                const start = self.pos;
                if (b < 128) {
                    self.pos += 1;
                } else {
                    const width = std.unicode.utf8ByteSequenceLength(b) catch return self.stop(start, "invalid UTF-8");
                    if (width > self.data.len - start) return self.stop(start, "invalid UTF-8");
                    _ = std.unicode.utf8Decode(self.data[start..][0..width]) catch return self.stop(start, "invalid UTF-8");
                    self.pos += width;
                }
                if (key) |k| k.append(self.data[start..self.pos]);
            }
        }
    }

    fn digits(self: *Checker) CheckError!void {
        if (!std.ascii.isDigit(try self.peek())) return self.stop(self.pos, "invalid number");
        while (self.pos < self.data.len and std.ascii.isDigit(self.data[self.pos])) self.pos += 1;
    }

    fn number(self: *Checker) CheckError!?i64 {
        const negative = self.take('-');
        const start = self.pos;
        if (!self.take('0')) try self.digits();
        const whole = self.data[start..self.pos];
        var exact = true;
        if (self.take('.')) {
            exact = false;
            try self.digits();
        }
        if (self.take('e') or self.take('E')) {
            exact = false;
            if (!self.take('+')) _ = self.take('-');
            try self.digits();
        }
        if (!exact) return null;
        // Eight significant digits exceed every schema upper bound.
        var n: i64 = 0;
        for (whole[0..@min(whole.len, 8)]) |b| n = n * 10 + (b - '0');
        return if (negative) -n else n;
    }

    fn word(self: *Checker, expected: []const u8) CheckError!void {
        for (expected) |b| {
            if (try self.peek() != b) return self.stop(self.pos, "unexpected character");
            self.pos += 1;
        }
    }

    fn member(self: *Checker, fields: []const Field, seen: *std.StringHashMapUnmanaged(void), arena: std.mem.Allocator) CheckError!Field {
        const at = self.pos;
        if (try self.peek() != '"') return self.stop(at, "expected a string key");
        var key: Key = .{};
        _ = try self.string(&key);
        if (key.len > key.bytes.len) {
            try self.report(at, "key is longer than 256 bytes", .{});
            return ignored;
        }
        const decoded = key.bytes[0..key.len];
        const entry = try seen.getOrPut(arena, decoded);
        if (!entry.found_existing) {
            entry.key_ptr.* = try arena.dupe(u8, decoded);
            for (fields) |field| {
                if (std.mem.eql(u8, decoded, field.name)) return field;
            }
        }
        const raw = self.data[at..self.pos];
        const what: []const u8 = if (entry.found_existing) "duplicate field" else "unknown field";
        if (plain(raw)) {
            try self.report(at, "{s} {s}", .{ what, raw });
        } else try self.report(at, "{s}", .{what});
        return ignored;
    }

    fn object(self: *Checker, fields: []const Field, depth: usize) CheckError!void {
        if (depth > 16) return self.stop(self.pos, "nesting is deeper than 16 levels");
        var arena = std.heap.ArenaAllocator.init(self.gpa);
        defer arena.deinit();
        var seen: std.StringHashMapUnmanaged(void) = .empty;
        self.pos += 1;
        self.space();
        if (try self.peek() != '}') {
            while (true) {
                const field = try self.member(fields, &seen, arena.allocator());
                self.space();
                if (try self.peek() != ':') return self.stop(self.pos, "expected ':' after the key");
                self.pos += 1;
                try self.value(field, depth);
                self.space();
                if (try self.peek() == '}') break;
                if (!self.take(',')) return self.stop(self.pos, "expected ',' or '}'");
                self.space();
            }
        }
        for (fields) |field| {
            if (field.required and !seen.contains(field.name)) {
                try self.report(self.pos, "missing required field \"{s}\"", .{field.name});
            }
        }
        self.pos += 1;
    }

    fn array(self: *Checker, field: Field, depth: usize) CheckError!void {
        if (depth > 16) return self.stop(self.pos, "nesting is deeper than 16 levels");
        const tags = field.kind == .tags;
        if (!tags) try self.wrong(self.pos, field);
        self.pos += 1;
        self.space();
        if (self.take(']')) return;
        var count: usize = 0;
        while (true) : (count += 1) {
            if (tags and count == 8) try self.report(self.pos, "tags may have at most 8 items", .{});
            try self.value(if (tags) tag else ignored, depth);
            self.space();
            if (try self.peek() == ']') {
                self.pos += 1;
                return;
            }
            if (!self.take(',')) return self.stop(self.pos, "expected ',' or ']'");
            self.space();
        }
    }

    fn value(self: *Checker, field: Field, depth: usize) CheckError!void {
        self.space();
        const at = self.pos;
        switch (try self.peek()) {
            '{' => {
                const fields: []const Field = switch (field.kind) {
                    .document => &root_fields,
                    .limits => &limit_fields,
                    else => blk: {
                        try self.wrong(at, field);
                        break :blk &.{};
                    },
                };
                try self.object(fields, depth + 1);
            },
            '[' => try self.array(field, depth + 1),
            '"' => {
                const chars: i64 = @intCast(try self.string(null));
                if (field.kind != .text) return self.wrong(at, field);
                if (chars < field.low or chars > field.high) {
                    try self.report(at, "{s} must have {d} to {d} characters", .{ field.name, field.low, field.high });
                }
            },
            '-', '0'...'9' => {
                const n = try self.number();
                if (field.kind != .whole or n == null) return self.wrong(at, field);
                if (n.? < field.low or n.? > field.high) {
                    try self.report(at, "{s} must be between {d} and {d}", .{ field.name, field.low, field.high });
                }
            },
            't', 'f' => |b| {
                try self.word(if (b == 't') "true" else "false");
                if (field.kind != .flag) try self.wrong(at, field);
            },
            'n' => {
                try self.word("null");
                try self.wrong(at, field);
            },
            else => return self.stop(at, "unexpected character"),
        }
    }

    fn check(self: *Checker) CheckError!void {
        try self.value(document, 0);
        self.space();
        if (self.pos < self.data.len) return self.stop(self.pos, "unexpected content after the document");
    }
};

fn fail(why: []const u8) u8 {
    std.debug.print("config_check: {s}\n", .{why});
    return 2;
}

pub fn main(init: std.process.Init) u8 {
    var buffer: [4096]u8 = undefined;
    var stdin = std.Io.File.stdin().readerStreaming(init.io, &buffer);
    const data = stdin.interface.allocRemaining(init.gpa, .limited(input_limit)) catch |err| return switch (err) {
        error.StreamTooLong => fail("input is larger than 4 MiB"),
        error.OutOfMemory => fail("out of memory"),
        else => fail("input read failed"),
    };
    defer init.gpa.free(data);
    var stdout = std.Io.File.stdout().writerStreaming(init.io, &buffer);
    var checker: Checker = .{ .data = data, .gpa = init.gpa, .out = &stdout.interface };
    checker.check() catch |err| switch (err) {
        error.Stopped => {},
        error.OutOfMemory => return fail("out of memory"),
        error.WriteFailed => return fail("output write failed"),
    };
    stdout.interface.flush() catch return fail("output write failed");
    return if (checker.problems == 0) 0 else 1;
}
