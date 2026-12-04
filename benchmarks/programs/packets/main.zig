const std = @import("std");

const input_limit = 64 * 1024 * 1024;
const ParseError = error{ InvalidTag, TruncatedFrame, ChecksumMismatch };
const Report = struct {
    frames: usize = 0,
    payload_bytes: usize = 0,
    by_tag: [3]usize = .{ 0, 0, 0 },
    digest: u32 = 1,
};

fn summarize(data: []const u8) ParseError!Report {
    var report: Report = .{};
    var offset: usize = 0;
    while (offset < data.len) {
        const remaining = data.len - offset;
        if (remaining < 3) return error.TruncatedFrame;
        const tag = data[offset];
        if (tag < 1 or tag > 3) return error.InvalidTag;
        const length: usize = std.mem.readInt(u16, data[offset + 1 ..][0..2], .little);
        if (remaining < length + 4) return error.TruncatedFrame;

        const trailer = offset + 3 + length;
        var sum: u32 = 0;
        for (data[offset..trailer]) |byte| {
            sum += byte;
            report.digest = (report.digest * 257 + byte) % 65521;
        }
        const checksum = data[trailer];
        if (sum % 256 != checksum) return error.ChecksumMismatch;
        report.digest = (report.digest * 257 + checksum) % 65521;
        report.frames += 1;
        report.payload_bytes += length;
        report.by_tag[tag - 1] += 1;
        offset = trailer + 1;
    }
    return report;
}

fn readReport(init: std.process.Init) (ParseError || error{ InputFailed, AllocationFailed })!Report {
    var buffer: [4096]u8 = undefined;
    var stdin = std.Io.File.stdin().readerStreaming(init.io, &buffer);
    const data = stdin.interface.allocRemaining(init.gpa, .limited(input_limit)) catch |err| switch (err) {
        error.OutOfMemory, error.StreamTooLong => return error.AllocationFailed,
        error.ReadFailed => return error.InputFailed,
    };
    defer init.gpa.free(data);
    return summarize(data);
}

pub fn main(init: std.process.Init) !u8 {
    var buffer: [256]u8 = undefined;
    var stdout = std.Io.File.stdout().writerStreaming(init.io, &buffer);
    const out = &stdout.interface;
    const r = readReport(init) catch |err| {
        const message = switch (err) {
            error.InvalidTag => "invalid tag",
            error.TruncatedFrame => "truncated frame",
            error.ChecksumMismatch => "checksum mismatch",
            error.InputFailed => "input read failed",
            error.AllocationFailed => "allocation failed",
        };
        try out.print("{s}\n", .{message});
        try out.flush();
        return 1;
    };
    try out.print("frames {d} bytes {d} tags {d} {d} {d} digest {d}\n", .{
        r.frames, r.payload_bytes, r.by_tag[0], r.by_tag[1], r.by_tag[2], r.digest,
    });
    try out.flush();
    return 0;
}
