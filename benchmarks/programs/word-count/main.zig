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

const Summary = struct { words: u64 = 0, distinct: usize = 0, most: u32 = 0, squares: u64 = 0 };

fn count(gpa: std.mem.Allocator, data: []const u8) !Summary {
    var counts: std.StringHashMapUnmanaged(u32) = .empty;
    defer counts.deinit(gpa);
    try counts.ensureTotalCapacity(gpa, 1024);
    var s: Summary = .{};
    var pos: usize = 0;
    while (pos < data.len) {
        while (pos < data.len and space(data[pos])) pos += 1;
        const start = pos;
        while (pos < data.len and !space(data[pos])) : (pos += 1) {
            if (data[pos] < 33 or data[pos] > 126) return error.InvalidByte;
        }
        if (pos == start) continue;
        const entry = try counts.getOrPut(gpa, data[start..pos]);
        if (!entry.found_existing) entry.value_ptr.* = 0;
        entry.value_ptr.* += 1;
        const seen = entry.value_ptr.*;
        s.words += 1;
        s.squares += 2 * @as(u64, seen) - 1;
        s.most = @max(s.most, seen);
    }
    s.distinct = counts.count();
    return s;
}

pub fn main(init: std.process.Init) !u8 {
    var buffer: [256]u8 = undefined;
    var stdout = std.Io.File.stdout().writerStreaming(init.io, &buffer);
    const out = &stdout.interface;
    const data = readInput(init);
    defer if (data) |d| init.gpa.free(d);
    const s = if (data) |d| count(init.gpa, d) catch null else null;
    if (s == null) {
        try out.print("error\n", .{});
        try out.flush();
        return 1;
    }
    try out.print("words {d} distinct {d} max {d} squares {d}\n", .{ s.?.words, s.?.distinct, s.?.most, s.?.squares });
    try out.flush();
    return 0;
}
