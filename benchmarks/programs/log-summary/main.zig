// Same physical line limit, validation order and report as applications/log_summary.
const std = @import("std");

const chunk_size = 65536;
const name_limit = 64;
const Service = struct {
    name: []const u8,
    count: u64 = 0,
    errors: u64 = 0,
    total: u64 = 0,
    longest: u32 = 0,

    fn busier(_: void, a: Service, b: Service) bool {
        return a.count > b.count;
    }
};
const Problem = struct { number: u64, reason: []const u8 };

fn isTime(text: []const u8) bool {
    const shape = "0000-00-00T00:00:00Z";
    if (text.len != shape.len) return false;
    for (text, shape) |byte, pattern| {
        if (pattern == '0') {
            if (byte < '0' or byte > '9') return false;
        } else if (byte != pattern) return false;
    }
    return true;
}

fn duration(text: []const u8) error{ BadCharacter, OutOfRange }!u32 {
    const negative = text[0] == '-';
    const digits = if (negative or text[0] == '+') text[1..] else text;
    if (digits.len == 0) return error.BadCharacter;
    // Keep checking characters after overflow. A bad digit takes precedence.
    const limit: u64 = std.math.maxInt(u32);
    var value: u64 = 0;
    for (digits) |byte| {
        if (byte < '0' or byte > '9') return error.BadCharacter;
        if (value <= limit) value = value * 10 + (byte - '0');
    }
    if (value > limit or (negative and value != 0)) return error.OutOfRange;
    return @intCast(value);
}

const Summary = struct {
    services: std.ArrayList(Service) = .empty,
    indices: std.StringHashMapUnmanaged(usize) = .empty,
    width: usize = "service".len,
    malformed: u64 = 0,
    first: [5]Problem = undefined,

    fn reject(self: *Summary, number: u64, reason: []const u8) void {
        if (self.malformed < self.first.len) self.first[@intCast(self.malformed)] = .{ .number = number, .reason = reason };
        self.malformed += 1;
    }

    fn add(self: *Summary, arena: std.mem.Allocator, number: u64, line: []const u8) !void {
        var fields = std.mem.tokenizeAny(u8, line, " \t\r");
        const timestamp = fields.next() orelse return;
        if (!isTime(timestamp)) return self.reject(number, "time is not YYYY-MM-DDTHH:MM:SSZ");
        const level = fields.next() orelse "";
        const failed = std.mem.eql(u8, level, "ERROR");
        if (!failed and !std.mem.eql(u8, level, "INFO") and !std.mem.eql(u8, level, "WARN") and !std.mem.eql(u8, level, "DEBUG"))
            return self.reject(number, "level is not DEBUG, INFO, WARN or ERROR");
        const name = fields.next() orelse "";
        const bad_name = "service is not 1 to 64 printable characters";
        if (name.len == 0 or name.len > name_limit) return self.reject(number, bad_name);
        for (name) |byte| {
            if (byte < '!' or byte > '~') return self.reject(number, bad_name);
        }
        const text = fields.next() orelse return self.reject(number, "duration is missing");
        const ms = duration(text) catch |err| return self.reject(number, switch (err) {
            error.BadCharacter => "duration: bad character",
            error.OutOfRange => "duration: value out of range",
        });
        if (fields.rest().len == 0) return self.reject(number, "message is missing");

        const entry = try self.indices.getOrPut(arena, name);
        if (!entry.found_existing) {
            // The input buffer is reused. Keep one owned name per service.
            entry.key_ptr.* = try arena.dupe(u8, name);
            entry.value_ptr.* = self.services.items.len;
            try self.services.append(arena, .{ .name = entry.key_ptr.* });
            self.width = @max(self.width, name.len);
        }
        const service = &self.services.items[entry.value_ptr.*];
        service.count += 1;
        service.errors += @intFromBool(failed);
        service.total += ms;
        service.longest = @max(service.longest, ms);
    }

    fn read(self: *Summary, arena: std.mem.Allocator, io: std.Io, input: std.Io.File) !void {
        var chunk: [chunk_size]u8 = undefined;
        var used: usize = 0;
        var number: u64 = 1;
        var skipping = false;
        while (true) {
            const n = input.readStreaming(io, &.{chunk[used..]}) catch |err| switch (err) {
                error.EndOfStream => break,
                else => return error.ReadFailed,
            };
            const end = used + n;
            var start: usize = 0;
            var scan = used;
            while (std.mem.findScalarPos(u8, chunk[0..end], scan, '\n')) |lf| {
                if (!skipping) try self.add(arena, number, chunk[start..lf]);
                number += 1;
                skipping = false;
                start = lf + 1;
                scan = start;
            }
            used = end - start;
            if (used == chunk.len) {
                if (!skipping) self.reject(number, "line too long");
                skipping = true;
                used = 0;
            } else if (start != 0) {
                @memmove(chunk[0..used], chunk[start..end]);
            }
        }
        if (!skipping) try self.add(arena, number, chunk[0..used]);
    }

    fn report(self: *Summary, out: *std.Io.Writer) !void {
        // Stable ordering preserves first appearance for ties.
        std.mem.sort(Service, self.services.items, {}, Service.busier);
        var label: [name_limit]u8 = @splat(' ');
        @memcpy(label[0.."service".len], "service");
        try out.print("{s}{s:>10}{s:>10}{s:>14}{s:>12}\n", .{ label[0..self.width], "count", "errors", "mean ms", "max ms" });
        for (self.services.items) |service| {
            @memcpy(label[0..service.name.len], service.name);
            @memset(label[service.name.len..self.width], ' ');
            const mean = (service.total * 10 + service.count / 2) / service.count;
            try out.print("{s}{d:>10}{d:>10}{d:>12}.{d}{d:>12}\n", .{ label[0..self.width], service.count, service.errors, mean / 10, mean % 10, service.longest });
        }
        try out.print("malformed lines: {d}\n", .{self.malformed});
        for (self.first[0..@min(self.first.len, self.malformed)]) |problem| {
            try out.print("  line {d}: {s}\n", .{ problem.number, problem.reason });
        }
    }
};

fn fail(why: []const u8) u8 {
    std.debug.print("log_summary: {s}\n", .{why});
    return 1;
}

pub fn main(init: std.process.Init) !u8 {
    const arena = init.arena.allocator();
    const args = try init.minimal.args.toSlice(arena);
    if (args.len > 2) return fail("usage: log_summary [FILE]");
    const input = if (args.len == 2)
        std.Io.Dir.cwd().openFile(init.io, args[1], .{}) catch return fail("input open failed")
    else
        std.Io.File.stdin();
    defer if (args.len == 2) input.close(init.io);
    var summary: Summary = .{};
    summary.read(arena, init.io, input) catch |err| switch (err) {
        error.ReadFailed => return fail("input read failed"),
        error.OutOfMemory => return fail("out of memory"),
    };
    var buffer: [4096]u8 = undefined;
    var stdout = std.Io.File.stdout().writerStreaming(init.io, &buffer);
    try summary.report(&stdout.interface);
    try stdout.interface.flush();
    return 0;
}
