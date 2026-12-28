const std = @import("std");

fn checksum(data: []const u8) u64 {
    var sum: u64 = 0;
    for (data) |byte| sum +%= byte;
    return sum;
}

pub fn main(init: std.process.Init) !u8 {
    var buffer: [4096]u8 = undefined;
    var stdin = std.Io.File.stdin().readerStreaming(init.io, &buffer);
    const data = stdin.interface.allocRemaining(init.gpa, .unlimited) catch return 1;
    defer init.gpa.free(data);

    var matched: u64 = 0;
    var missing: u64 = 0;
    var left_bytes: u64 = 0;
    var right_bytes: u64 = 0;
    var left_sum: u64 = 0;
    var right_sum: u64 = 0;
    // Keep empty lines, including the final one after a trailing LF.
    var lines = std.mem.splitScalar(u8, data, '\n');
    while (lines.next()) |line| {
        const separator = std.mem.findScalarPos(u8, line, 0, '=') orelse {
            missing += 1;
            continue;
        };
        const left = line[0..separator];
        const right = line[separator + 1 ..];
        matched += 1;
        left_bytes += left.len;
        right_bytes += right.len;
        left_sum +%= checksum(left);
        right_sum +%= checksum(right);
    }

    var output: [128]u8 = undefined;
    var stdout = std.Io.File.stdout().writerStreaming(init.io, &output);
    try stdout.interface.print("{d} {d} {d} {d} {d} {d}\n", .{
        matched, missing, left_bytes, right_bytes, left_sum, right_sum,
    });
    try stdout.interface.flush();
    return 0;
}
