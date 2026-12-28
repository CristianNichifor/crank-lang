const std = @import("std");

fn readRounds(io: std.Io) ?u32 {
    var buffer: [16]u8 = undefined;
    var stdin = std.Io.File.stdin().readerStreaming(io, &buffer);
    var data: [16]u8 = undefined;
    var size = stdin.interface.readSliceShort(&data) catch return null;
    if (size > 0 and data[size - 1] == '\n') size -= 1;
    if (size == 0 or size > 9) return null;
    var n: u32 = 0;
    for (data[0..size]) |digit| {
        if (digit < '0' or digit > '9') return null;
        n = n * 10 + (digit - '0');
    }
    return if (n <= 100_000_000) n else null;
}

pub fn main(init: std.process.Init) !u8 {
    var buffer: [128]u8 = undefined;
    var stdout = std.Io.File.stdout().writerStreaming(init.io, &buffer);
    const out = &stdout.interface;
    const rounds = readRounds(init.io) orelse {
        try out.print("error\n", .{});
        try out.flush();
        return 1;
    };

    var fnv64: u64 = 14695981039346656037;
    var fnv32: u32 = 2166136261;
    var h64: u64 = 0;
    var h32: u32 = 0;
    var word: u32 = 0;
    while (word < rounds) : (word += 1) {
        const byte = word & 255;
        fnv64 = (fnv64 ^ byte) *% 1099511628211;
        fnv32 = (fnv32 ^ byte) *% 16777619;
        const x64 = h64 +% (@as(u64, word) *% 14029467366897019727);
        const x32 = h32 +% (word *% 2246822519);
        h64 = ((x64 << 31) | (x64 >> 33)) *% 11400714785074694791;
        h32 = ((x32 << 13) | (x32 >> 19)) *% 2654435761;
    }
    try out.print("{d} {d} {d} {d}\n", .{ fnv64, fnv32, h64, h32 });
    try out.flush();
    return 0;
}
