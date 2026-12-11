const std = @import("std");

const input_limit = 64 * 1024 * 1024;
const key_limit = 16;

fn readInput(init: std.process.Init) ?[]u8 {
    var buffer: [4096]u8 = undefined;
    var stdin = std.Io.File.stdin().readerStreaming(init.io, &buffer);
    return stdin.interface.allocRemaining(init.gpa, .limited(input_limit)) catch null;
}

fn keyByte(byte: u8) bool {
    return (byte >= 'a' and byte <= 'z') or (byte >= '0' and byte <= '9') or byte == '_';
}

const Group = struct { count: u64 = 0, sum: u64 = 0 };
const Summary = struct { rows: u64 = 0, groups: usize = 0, total: u64 = 0, top: u64 = 0, squares: u64 = 0 };

fn group(gpa: std.mem.Allocator, data: []const u8) !Summary {
    var groups: std.StringHashMapUnmanaged(Group) = .empty;
    defer groups.deinit(gpa);
    try groups.ensureTotalCapacity(gpa, 1024);
    var s: Summary = .{};
    var pos: usize = 0;
    while (pos < data.len) {
        const start = pos;
        while (pos < data.len and pos - start <= key_limit and keyByte(data[pos])) pos += 1;
        const key = data[start..pos];
        if (key.len == 0 or key.len > key_limit or pos == data.len or data[pos] != ',') return error.InvalidRow;
        pos += 1;
        var digits: usize = 0;
        var value: u64 = 0;
        while (pos < data.len and data[pos] != '\n') : (pos += 1) {
            if (data[pos] < '0' or data[pos] > '9' or digits == 10) return error.InvalidRow;
            value = value * 10 + (data[pos] - '0');
            digits += 1;
        }
        if (digits == 0 or value > std.math.maxInt(u32)) return error.InvalidRow;
        if (pos < data.len) pos += 1;
        const entry = try groups.getOrPut(gpa, key);
        if (!entry.found_existing) entry.value_ptr.* = .{};
        const g = entry.value_ptr;
        g.count += 1;
        g.sum += value;
        s.rows += 1;
        s.total += value;
        s.squares += 2 * g.count - 1;
        s.top = @max(s.top, g.sum);
    }
    s.groups = groups.count();
    return s;
}

pub fn main(init: std.process.Init) !u8 {
    var buffer: [256]u8 = undefined;
    var stdout = std.Io.File.stdout().writerStreaming(init.io, &buffer);
    const out = &stdout.interface;
    const data = readInput(init);
    defer if (data) |d| init.gpa.free(d);
    const s = if (data) |d| group(init.gpa, d) catch null else null;
    if (s == null) {
        try out.print("error\n", .{});
        try out.flush();
        return 1;
    }
    try out.print("rows {d} groups {d} total {d} top {d} squares {d}\n", .{ s.?.rows, s.?.groups, s.?.total, s.?.top, s.?.squares });
    try out.flush();
    return 0;
}
