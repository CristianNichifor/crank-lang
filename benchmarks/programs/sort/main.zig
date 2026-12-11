const std = @import("std");

const input_limit = 64 * 1024 * 1024;

fn readInput(init: std.process.Init) ?[]u8 {
    var buffer: [4096]u8 = undefined;
    var stdin = std.Io.File.stdin().readerStreaming(init.io, &buffer);
    return stdin.interface.allocRemaining(init.gpa, .limited(input_limit)) catch null;
}

/// Each LF-separated piece is 1..10 ASCII digits whose value fits in u32;
/// a final LF ends the last piece instead of opening one.
fn parse(gpa: std.mem.Allocator, data: []const u8) ![]u32 {
    var count: usize = std.mem.count(u8, data, "\n");
    if (data.len > 0 and data[data.len - 1] != '\n') count += 1;
    const values = try gpa.alloc(u32, count);
    errdefer gpa.free(values);
    var at: usize = 0;
    var pos: usize = 0;
    while (pos < data.len) : (pos += 1) {
        const start = pos;
        var n: u64 = 0;
        while (pos < data.len and data[pos] != '\n') : (pos += 1) {
            if (data[pos] < '0' or data[pos] > '9' or pos - start == 10) return error.InvalidInput;
            n = n * 10 + (data[pos] - '0');
        }
        if (pos == start or n > std.math.maxInt(u32)) return error.InvalidInput;
        values[at] = @intCast(n);
        at += 1;
    }
    return values;
}

fn radixPass(source: []const u32, target: []u32, shift: u5) void {
    var counts: [256]usize = @splat(0);
    for (source) |v| counts[(v >> shift) & 255] += 1;
    var total: usize = 0;
    for (&counts) |*c| {
        const count = c.*;
        c.* = total;
        total += count;
    }
    for (source) |v| {
        const bucket = (v >> shift) & 255;
        target[counts[bucket]] = v;
        counts[bucket] += 1;
    }
}

const Summary = struct { count: usize = 0, distinct: u64 = 0, min: u32 = 0, max: u32 = 0, digest: u64 = 0 };

fn sort(gpa: std.mem.Allocator, data: []const u8) !Summary {
    const values = try parse(gpa, data);
    defer gpa.free(values);
    const scratch = try gpa.alloc(u32, values.len);
    defer gpa.free(scratch);
    radixPass(values, scratch, 0);
    radixPass(scratch, values, 8);
    radixPass(values, scratch, 16);
    radixPass(scratch, values, 24);
    var s: Summary = .{ .count = values.len };
    for (values, 0..) |v, i| {
        if (i == 0 or v != values[i - 1]) {
            s.distinct += 1;
            s.digest = (s.digest * 31 + v) % 1000000007;
        }
    }
    if (values.len > 0) {
        s.min = values[0];
        s.max = values[values.len - 1];
    }
    return s;
}

pub fn main(init: std.process.Init) !u8 {
    var buffer: [256]u8 = undefined;
    var stdout = std.Io.File.stdout().writerStreaming(init.io, &buffer);
    const out = &stdout.interface;
    const data = readInput(init);
    defer if (data) |d| init.gpa.free(d);
    const s = if (data) |d| sort(init.gpa, d) catch null else null;
    if (s == null) {
        try out.print("error\n", .{});
        try out.flush();
        return 1;
    }
    try out.print("count {d} distinct {d} min {d} max {d} digest {d}\n", .{ s.?.count, s.?.distinct, s.?.min, s.?.max, s.?.digest });
    try out.flush();
    return 0;
}
