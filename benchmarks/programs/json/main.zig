const std = @import("std");

const input_limit = 64 * 1024 * 1024;

fn readInput(init: std.process.Init) ?[]u8 {
    var buffer: [4096]u8 = undefined;
    var stdin = std.Io.File.stdin().readerStreaming(init.io, &buffer);
    return stdin.interface.allocRemaining(init.gpa, .limited(input_limit)) catch null;
}

fn space(byte: u8) bool {
    return byte == ' ' or byte == '\n' or byte == '\t' or byte == '\r';
}

fn digit(byte: u8) bool {
    return byte >= '0' and byte <= '9';
}

fn escape(byte: u8) bool {
    return switch (byte) {
        '"', '\\', '/', 'b', 'f', 'n', 'r', 't' => true,
        else => false,
    };
}

/// Recursive descent over the input bytes; error.Invalid marks invalid input.
const Stats = struct {
    data: []const u8,
    pos: usize = 0,
    objects: u64 = 0,
    arrays: u64 = 0,
    strings: u64 = 0,
    chars: u64 = 0,
    numbers: u64 = 0,
    sum: i64 = 0,
    literals: u64 = 0,
    depth: u64 = 0,

    /// The first position at or after start that is not whitespace.
    fn blankEnd(s: *const Stats, start: usize) usize {
        var pos = start;
        while (pos < s.data.len and space(s.data[pos])) pos += 1;
        return pos;
    }

    fn skip(s: *Stats) void {
        s.pos = s.blankEnd(s.pos);
    }

    fn expect(s: *Stats, byte: u8) !void {
        if (s.pos >= s.data.len or s.data[s.pos] != byte) return error.Invalid;
        s.pos += 1;
    }

    /// The member colon with the whitespace around it, in one local scan.
    fn colon(s: *Stats) !void {
        const pos = s.blankEnd(s.pos);
        if (pos >= s.data.len or s.data[pos] != ':') return error.Invalid;
        s.pos = s.blankEnd(pos + 1);
    }

    /// Starts at the opening quote. Characters are the scanned bytes less one
    /// per escape, so the plain-byte loop advances only the position.
    fn string(s: *Stats) !void {
        const start = s.pos + 1;
        var pos = start;
        var escapes: u64 = 0;
        while (true) : (pos += 1) {
            if (pos >= s.data.len) return error.Invalid;
            const byte = s.data[pos];
            if (byte == '"') break;
            if (byte == '\\') {
                pos += 1;
                if (pos >= s.data.len or !escape(s.data[pos])) return error.Invalid;
                escapes += 1;
            } else if (byte < 32 or byte > 126) {
                return error.Invalid;
            }
        }
        s.pos = pos + 1;
        s.strings += 1;
        s.chars += pos - start - escapes;
    }

    fn number(s: *Stats) !void {
        var pos = s.pos;
        const negative = s.data[pos] == '-';
        if (negative) pos += 1;
        const start = pos;
        var n: i64 = 0;
        if (pos < s.data.len and s.data[pos] == '0') {
            pos += 1;
        } else {
            while (pos < s.data.len and digit(s.data[pos])) : (pos += 1) {
                if (pos - start == 18) return error.Invalid;
                n = n * 10 + (s.data[pos] - '0');
            }
        }
        if (pos == start) return error.Invalid;
        if (negative) n = -n;
        s.sum = std.math.add(i64, s.sum, n) catch return error.Invalid;
        s.numbers += 1;
        s.pos = pos;
    }

    fn enter(s: *Stats, depth: u64) !void {
        if (depth > 64) return error.Invalid;
        s.depth = @max(s.depth, depth);
        s.pos += 1;
        s.skip();
    }

    /// After a member or element: true for a comma, false for the closing byte.
    fn separator(s: *Stats, close: u8) !bool {
        const pos = s.blankEnd(s.pos);
        if (pos >= s.data.len) return error.Invalid;
        const byte = s.data[pos];
        if (byte == ',') {
            s.pos = s.blankEnd(pos + 1);
            return true;
        }
        if (byte != close) return error.Invalid;
        s.pos = pos + 1;
        return false;
    }

    fn object(s: *Stats, depth: u64) !void {
        try s.enter(depth);
        s.objects += 1;
        if (s.pos < s.data.len and s.data[s.pos] == '}') {
            s.pos += 1;
            return;
        }
        var more = true;
        while (more) {
            if (s.pos >= s.data.len or s.data[s.pos] != '"') return error.Invalid;
            try s.string();
            try s.colon();
            try s.value(depth);
            more = try s.separator('}');
        }
    }

    fn array(s: *Stats, depth: u64) !void {
        try s.enter(depth);
        s.arrays += 1;
        if (s.pos < s.data.len and s.data[s.pos] == ']') {
            s.pos += 1;
            return;
        }
        var more = true;
        while (more) {
            try s.value(depth);
            more = try s.separator(']');
        }
    }

    /// One bounds check for the three bytes after the literal's first.
    fn literal(s: *Stats, rest: *const [3]u8) !void {
        if (s.data.len - s.pos < 4) return error.Invalid;
        const found = s.data[s.pos + 1 ..][0..3];
        if (found[0] != rest[0] or found[1] != rest[1] or found[2] != rest[2]) return error.Invalid;
        s.pos += 4;
    }

    fn value(s: *Stats, depth: u64) error{Invalid}!void {
        if (s.pos >= s.data.len) return error.Invalid;
        switch (s.data[s.pos]) {
            '{' => return s.object(depth + 1),
            '[' => return s.array(depth + 1),
            '"' => return s.string(),
            '-', '0'...'9' => return s.number(),
            't' => try s.literal("rue"),
            'n' => try s.literal("ull"),
            'f' => {
                try s.literal("als");
                try s.expect('e');
            },
            else => return error.Invalid,
        }
        s.literals += 1;
    }
};

fn parse(data: []const u8) ?Stats {
    var s: Stats = .{ .data = data };
    s.skip();
    s.value(0) catch return null;
    s.skip();
    return if (s.pos == data.len) s else null;
}

pub fn main(init: std.process.Init) !u8 {
    var buffer: [256]u8 = undefined;
    var stdout = std.Io.File.stdout().writerStreaming(init.io, &buffer);
    const out = &stdout.interface;
    const data = readInput(init);
    defer if (data) |d| init.gpa.free(d);
    const s = if (data) |d| parse(d) else null;
    if (s == null) {
        try out.print("error\n", .{});
        try out.flush();
        return 1;
    }
    const r = s.?;
    try out.print("objects {d} arrays {d} strings {d} chars {d} numbers {d} sum {d} literals {d} depth {d}\n", .{ r.objects, r.arrays, r.strings, r.chars, r.numbers, r.sum, r.literals, r.depth });
    try out.flush();
    return 0;
}
