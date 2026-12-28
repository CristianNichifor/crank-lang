// Native POSIX port of applications/kv. Only keys and record offsets stay
// indexed. Read values from the pending append buffer or the file on demand.
const std = @import("std");
const File = std.Io.File;
const Dir = std.Io.Dir;
const Allocator = std.mem.Allocator;
const Bytes = []const u8;

const magic = "crank-kv 1\n";
const header = 16;
const deleted: u32 = 1 << 31;
const longest_key = 255;
const longest_value = 1048576;
const largest = 64 * 1024 * 1024;
const window_size = 1179648;
const block = 65536;

fn message(err: anyerror) Bytes {
    return switch (err) {
        error.Usage => "usage: kv FILE get KEY | set KEY VALUE | delete KEY | list | compact | batch",
        error.BadLine => "a line is: get KEY, set KEY VALUE or delete KEY",
        error.BadKey => "a key is 1 to 255 bytes of UTF-8 without spaces and control characters",
        error.ValueTooLong => "a value is at most 1048576 bytes",
        error.NotStore => "this file is not a store",
        error.Damaged => "the store is damaged; nothing was changed",
        error.StoreFull => "a store has at most 64 MiB; compact it or delete some keys",
        error.Locked => "another kv is writing to this store, or one was stopped; delete the .lock file if none is running",
        error.NoKey => "no such key",
        error.BatchStopped => "the batch stopped there; what came before that line is kept",
        error.FileNotFound => "no such file or directory",
        error.PathAlreadyExists => "file already exists",
        error.OutOfMemory => "allocation failed",
        error.ReadFailed => "input read failed",
        error.WriteFailed => "file write failed",
        error.SyncFailed => "file sync failed",
        error.RenameFailed => "rename failed",
        error.PathEscapes => "path escapes directory",
        error.InvalidSegment => "invalid path segment",
        error.AccessDenied, error.PermissionDenied, error.ReadOnlyFileSystem => "permission denied",
        error.IsDir => "path is a directory",
        error.NotDir => "path is not a directory",
        error.SymLinkLoop => "path crosses a symbolic link",
        else => "file open failed",
    };
}

const Command = struct {
    verb: enum { get, set, delete, list, compact, batch },
    key: Bytes = "",
    value: Bytes = "",

    fn checked(self: Command) !Command {
        if (self.key.len == 0 or self.key.len > longest_key) return error.BadKey;
        for (self.key) |b| {
            if (b <= ' ' or b == 127) return error.BadKey;
        }
        if (!std.unicode.utf8ValidateSlice(self.key)) return error.BadKey;
        if (self.value.len > longest_value) return error.ValueTooLong;
        return self;
    }

    fn fromArgs(args: []const [:0]const u8) !Command {
        if (args.len < 2) return error.Usage;
        const verb = args[1];
        if (args.len == 2) {
            if (std.mem.eql(u8, verb, "batch")) return .{ .verb = .batch };
            if (std.mem.eql(u8, verb, "list")) return .{ .verb = .list };
            if (std.mem.eql(u8, verb, "compact")) return .{ .verb = .compact };
        } else if (args.len == 3) {
            if (std.mem.eql(u8, verb, "get")) return checked(.{ .verb = .get, .key = args[2] });
            if (std.mem.eql(u8, verb, "delete")) return checked(.{ .verb = .delete, .key = args[2] });
        } else if (args.len == 4 and std.mem.eql(u8, verb, "set")) {
            return checked(.{ .verb = .set, .key = args[2], .value = args[3] });
        }
        return error.Usage;
    }

    fn fromLine(line: Bytes) !Command {
        if (std.mem.startsWith(u8, line, "get ")) return checked(.{ .verb = .get, .key = line[4..] });
        if (std.mem.startsWith(u8, line, "delete ")) return checked(.{ .verb = .delete, .key = line[7..] });
        if (!std.mem.startsWith(u8, line, "set ")) return error.BadLine;
        const sep = std.mem.findScalarPos(u8, line, 4, ' ') orelse return error.BadLine;
        return checked(.{ .verb = .set, .key = line[4..sep], .value = line[sep + 1 ..] });
    }
};

fn checkPath(name: Bytes) !void {
    if (name.len != 0 and name[0] == '/') return error.PathEscapes;
    if (!std.unicode.utf8ValidateSlice(name)) return error.InvalidSegment;
    var parts = std.mem.splitScalar(u8, name, '/');
    while (parts.next()) |part| {
        if (std.mem.eql(u8, part, "..")) return error.PathEscapes;
        if (part.len == 0 or std.mem.eql(u8, part, ".")) return error.InvalidSegment;
        for (part) |b| {
            if (b < ' ' or b == 127 or b == '\\' or b == ':') return error.InvalidSegment;
        }
    }
}

fn readAt(file: File, io: std.Io, dest: []u8, offset: usize) !void {
    const n = file.readPositionalAll(io, dest, offset) catch return error.ReadFailed;
    if (n != dest.len) return error.ReadFailed;
}

fn appendFile(name: Bytes) !File {
    const fd = try std.posix.openat(Dir.cwd().handle, name, .{
        .ACCMODE = .WRONLY,
        .APPEND = true,
        .CLOEXEC = true,
        .NOFOLLOW = true,
    }, 0);
    return .{ .handle = fd, .flags = .{ .nonblocking = false } };
}

fn replaceFile(io: std.Io, name: Bytes, bytes: Bytes, mode: ?File.Permissions) !void {
    var tmp = try Dir.cwd().createFileAtomic(io, name, .{ .replace = true, .permissions = mode orelse .default_file });
    defer tmp.deinit(io);
    if (mode) |permissions| try tmp.file.setPermissions(io, permissions);
    tmp.file.writeStreamingAll(io, bytes) catch return error.WriteFailed;
    tmp.file.sync(io) catch return error.SyncFailed;
    tmp.replace(io) catch return error.RenameFailed;
    const parent = try Dir.cwd().openFile(io, Dir.path.dirname(name) orelse ".", .{});
    defer parent.close(io);
    parent.sync(io) catch return error.SyncFailed;
}

fn allZeros(reader: *std.Io.Reader) !bool {
    while (true) {
        if (!std.mem.allEqual(u8, reader.buffered(), 0)) return false;
        reader.tossBuffered();
        reader.fill(1) catch |err| switch (err) {
            error.EndOfStream => return true,
            else => return err,
        };
    }
}

const Place = struct { offset: usize, len: usize };

const Store = struct {
    io: std.Io,
    gpa: Allocator,
    file: File,
    names: std.heap.ArenaAllocator,
    index: std.StringHashMapUnmanaged(Place) = .empty,
    whole: usize = magic.len,
    held: std.ArrayList(u8) = .empty,
    broken: bool = false,

    fn deinit(self: *Store) void {
        self.index.deinit(self.gpa);
        self.names.deinit();
        self.held.deinit(self.gpa);
    }

    fn remember(self: *Store, key: Bytes, offset: usize, len: usize) !void {
        const entry = try self.index.getOrPut(self.gpa, key);
        if (!entry.found_existing) entry.key_ptr.* = try self.names.allocator().dupe(u8, key);
        entry.value_ptr.* = .{ .offset = offset, .len = len };
    }

    // True means a partial tail. Readers ignore it, writers replace it before
    // appending. An invalid complete record is never silently discarded.
    fn scan(self: *Store) !bool {
        const window = try self.gpa.alloc(u8, window_size);
        defer self.gpa.free(window);
        var stream = self.file.readerStreaming(self.io, window);
        const reader = &stream.interface;
        const start = reader.take(magic.len) catch |err| switch (err) {
            error.EndOfStream => return error.NotStore,
            else => return err,
        };
        if (!std.mem.eql(u8, start, magic)) return error.NotStore;
        while (true) {
            const head = reader.peek(header) catch |err| switch (err) {
                error.EndOfStream => return reader.bufferedLen() != 0,
                else => return err,
            };
            const first = std.mem.readInt(u32, head[4..8], .little);
            const key_len: usize = first & ~deleted;
            const len: usize = std.mem.readInt(u32, head[8..12], .little);
            const crc = std.mem.readInt(u32, head[12..16], .little);
            if (std.hash.Crc32.hash(head[4..]) != std.mem.readInt(u32, head[0..4], .little) or
                key_len == 0 or key_len > longest_key or len > longest_value)
            {
                if (try allZeros(reader)) return true;
                return error.Damaged;
            }
            const record = reader.take(header + key_len + len) catch |err| switch (err) {
                error.EndOfStream => return true,
                else => return err,
            };
            if (std.hash.Crc32.hash(record[header..]) != crc) return error.Damaged;
            const key = record[header..][0..key_len];
            if (first & deleted != 0) {
                _ = self.index.remove(key);
            } else try self.remember(key, self.whole, len);
            self.whole += record.len;
        }
    }

    fn flush(self: *Store, end: File) !void {
        if (self.broken) return error.WriteFailed;
        if (self.held.items.len == 0) return;
        // A short write followed by an error must not replay the same prefix.
        self.broken = true;
        end.writeStreamingAll(self.io, self.held.items) catch return error.WriteFailed;
        self.broken = false;
        self.whole += self.held.items.len;
        self.held.clearRetainingCapacity();
    }

    fn finish(self: *Store, end: File) !void {
        try self.flush(end);
        end.sync(self.io) catch return error.SyncFailed;
    }

    fn change(self: *Store, end: File, command: Command) !void {
        const key = command.key;
        const value = command.value;
        const erase = command.verb == .delete;
        if (erase and !self.index.contains(key)) return error.NoKey;
        const size = header + key.len + value.len;
        const offset = self.whole + self.held.items.len;
        if (offset + size > largest) return error.StoreFull;
        const bytes = try self.held.addManyAsSlice(self.gpa, size);
        @memcpy(bytes[header..][0..key.len], key);
        @memcpy(bytes[header + key.len ..], value);
        const flags: u32 = if (erase) deleted else 0;
        std.mem.writeInt(u32, bytes[4..8], @as(u32, @intCast(key.len)) | flags, .little);
        std.mem.writeInt(u32, bytes[8..12], @intCast(value.len), .little);
        std.mem.writeInt(u32, bytes[12..16], std.hash.Crc32.hash(bytes[header..]), .little);
        std.mem.writeInt(u32, bytes[0..4], std.hash.Crc32.hash(bytes[4..header]), .little);
        if (erase) {
            _ = self.index.remove(key);
        } else try self.remember(key, offset, value.len);
        if (self.held.items.len >= block) try self.flush(end);
    }

    fn get(self: *Store, key: Bytes, scratch: []u8, out: *std.Io.Writer) !void {
        const place = self.index.get(key) orelse return error.NoKey;
        const at = place.offset + header + key.len;
        if (place.offset >= self.whole) {
            try out.writeAll(self.held.items[at - self.whole ..][0..place.len]);
        } else {
            const value = scratch[0..place.len];
            try readAt(self.file, self.io, value, at);
            try out.writeAll(value);
        }
        try out.writeByte('\n');
    }

    fn before(_: void, a: Bytes, b: Bytes) bool {
        return std.mem.lessThan(u8, a, b);
    }

    fn sorted(self: *Store) ![]Bytes {
        const keys = try self.gpa.alloc(Bytes, self.index.count());
        var iter = self.index.keyIterator();
        var i: usize = 0;
        while (iter.next()) |key| : (i += 1) keys[i] = key.*;
        std.mem.sort(Bytes, keys, {}, before);
        return keys;
    }

    fn rewrite(self: *Store, name: Bytes, unfinished: bool) !void {
        const info = try self.file.stat(self.io);
        if (unfinished) {
            const prefix = try self.gpa.alloc(u8, self.whole);
            defer self.gpa.free(prefix);
            try readAt(self.file, self.io, prefix, 0);
            return replaceFile(self.io, name, prefix, info.permissions);
        }
        const keys = try self.sorted();
        defer self.gpa.free(keys);
        var image: std.ArrayList(u8) = .empty;
        defer image.deinit(self.gpa);
        try image.appendSlice(self.gpa, magic);
        for (keys) |key| {
            const place = self.index.get(key).?;
            const record = try image.addManyAsSlice(self.gpa, header + key.len + place.len);
            try readAt(self.file, self.io, record, place.offset);
        }
        try replaceFile(self.io, name, image.items, info.permissions);
    }

    fn runLine(self: *Store, end: File, line: Bytes, scratch: []u8, out: *std.Io.Writer) !void {
        const command = try Command.fromLine(line);
        if (command.verb == .get) return self.get(command.key, scratch, out);
        return self.change(end, command);
    }

    fn batch(self: *Store, name: Bytes, out: *std.Io.Writer) !bool {
        var buffer: [block]u8 = undefined;
        var stdin = File.stdin().readerStreaming(self.io, &buffer);
        const script = try stdin.interface.allocRemaining(self.gpa, .unlimited);
        defer self.gpa.free(script);
        const end = try appendFile(name);
        defer end.close(self.io);
        const scratch = try self.gpa.alloc(u8, longest_value);
        defer self.gpa.free(scratch);
        var missing = false;
        var line: usize = 0;
        var at: usize = 0;
        while (at < script.len) {
            const stop = std.mem.findScalarPos(u8, script, at, '\n') orelse script.len;
            const text = script[at..stop];
            at = stop + 1;
            line += 1;
            self.runLine(end, text, scratch, out) catch |err| {
                if (err == error.NoKey) {
                    missing = true;
                    std.debug.print("kv: line {d}: no such key\n", .{line});
                    continue;
                }
                try self.finish(end);
                try out.flush();
                std.debug.print("kv: line {d}: {s}\n", .{ line, message(err) });
                return error.BatchStopped;
            };
        }
        try self.finish(end);
        try out.flush();
        return missing;
    }
};

// A missing or partially written file is replaced before the operation retries.
fn attempt(init: std.process.Init, name: Bytes, command: Command, out: *std.Io.Writer) !?bool {
    const io = init.io;
    const gpa = init.gpa;
    const file = Dir.cwd().openFile(io, name, .{ .follow_symlinks = false }) catch |err| {
        if (err != error.FileNotFound or (command.verb != .batch and command.verb != .set)) return err;
        try replaceFile(io, name, magic, null);
        return null;
    };
    defer file.close(io);
    var store: Store = .{ .file = file, .io = io, .gpa = gpa, .names = .init(gpa) };
    defer store.deinit();
    const unfinished = try store.scan();
    switch (command.verb) {
        .get => {
            const scratch = try gpa.alloc(u8, longest_value);
            defer gpa.free(scratch);
            try store.get(command.key, scratch, out);
            try out.flush();
        },
        .list => {
            const keys = try store.sorted();
            defer gpa.free(keys);
            for (keys) |key| {
                try out.writeAll(key);
                try out.writeByte('\n');
            }
            try out.flush();
        },
        else => {
            if (unfinished or command.verb == .compact) {
                try store.rewrite(name, unfinished);
                if (unfinished) {
                    std.debug.print("kv: dropped an unfinished write at the end of the store\n", .{});
                    return null;
                }
            } else if (command.verb == .batch) {
                return try store.batch(name, out);
            } else {
                if (command.verb == .delete and !store.index.contains(command.key)) return error.NoKey;
                const end = try appendFile(name);
                defer end.close(io);
                try store.change(end, command);
                try store.finish(end);
            }
        },
    }
    return false;
}

fn run(init: std.process.Init) !u8 {
    const args = try init.minimal.args.toSlice(init.arena.allocator());
    if (args.len < 3) return error.Usage;
    const command = try Command.fromArgs(args[1..]);
    const name = args[1];
    try checkPath(name);
    const writing = command.verb != .get and command.verb != .list;
    const lock: Bytes = if (writing) try std.fmt.allocPrint(init.arena.allocator(), "{s}.lock", .{name}) else "";
    if (writing) {
        const marker = Dir.cwd().createFile(init.io, lock, .{ .exclusive = true }) catch |err| switch (err) {
            error.PathAlreadyExists => return error.Locked,
            else => return err,
        };
        marker.close(init.io);
    }
    defer if (writing) Dir.cwd().deleteFile(init.io, lock) catch {};
    var buffer: [block]u8 = undefined;
    var stdout = File.stdout().writerStreaming(init.io, &buffer);
    while (true) {
        if (try attempt(init, name, command, &stdout.interface)) |missing| return @intFromBool(missing);
    }
}

pub fn main(init: std.process.Init) u8 {
    return run(init) catch |err| {
        std.debug.print("kv: {s}\n", .{message(err)});
        return if (err == error.NoKey) 1 else 2;
    };
}
