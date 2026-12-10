const std = @import("std");

const allocation_limit = 64 * 1024 * 1024;
const max_buckets = 1 << 20;
const initial_buckets = 8;
const hash_modulus = 1000000007;
const Allocator = std.mem.Allocator;
// Custom bounded bump baseline, not std.heap.ArenaAllocator. Zero-length
// logical buffers still own a header; subblock releases do not reclaim space.
const Bump = struct {
    storage: []align(16) u8,
    used: usize = 0,
    live: usize = 0,

    fn alloc(self: *Bump, comptime T: type, count: usize) Allocator.Error![]T {
        if (@alignOf(T) > 16 or @sizeOf(T) == 0) @compileError("unsupported arena element layout");
        if (count > allocation_limit / @sizeOf(T)) return error.OutOfMemory;
        const bytes = count * @sizeOf(T);
        const rounded = (bytes + 15) & ~@as(usize, 15);
        if (self.used > allocation_limit - 16 or rounded > allocation_limit - self.used - 16) return error.OutOfMemory;
        const at = @intFromPtr(self.storage.ptr) + self.used;
        const marker: *u64 = @ptrFromInt(at);
        marker.* = 1;
        const length: *u64 = @ptrFromInt(at + 8);
        length.* = bytes;
        self.used += 16 + rounded;
        self.live += 1;
        const data: [*]T = @ptrFromInt(at + 16);
        return data[0..count];
    }

    fn dupe(self: *Bump, comptime T: type, source: []const T) Allocator.Error![]T {
        const result = try self.alloc(T, source.len);
        @memcpy(result, source);
        return result;
    }

    fn free(self: *Bump, memory: anytype) void {
        const at = @intFromPtr(memory.ptr);
        const base = @intFromPtr(self.storage.ptr);
        if (at < base + 16 or at > base + self.storage.len) {
            std.debug.assert(memory.len == 0); // Default unowned empty descriptor.
            return;
        }
        const marker: *u64 = @ptrFromInt(at - 16);
        std.debug.assert(marker.* == 1 and self.live > 0);
        marker.* = 0;
        self.live -= 1;
    }
};

const Span = struct { start: usize, end: usize };
const Diagnostic = struct {
    kind: []const u8,
    span: Span,
};
const Assignment = struct {
    name: Span,
    contents: Span,
    decoded_length: usize,
};
const Line = union(enum) {
    ignored,
    section: Span,
    pair: Assignment,
    invalid: Diagnostic,
};
const Report = struct {
    entries: u64,
    section_bytes: u64 = 0,
    key_bytes: u64 = 0,
    value_bytes: u64 = 0,
    digest: u32 = 1,
};
const Result = union(enum) {
    ready: Report,
    invalid: Diagnostic,
};

const Entry = struct {
    section: []u8,
    key: []u8,
    value: []u8,
    allocation_padding: [3]usize = .{0, 0, 0},

    fn init(allocator: *Bump, section: []const u8, key: []const u8, source: []const u8, length: usize) !Entry {
        const owned_section = try allocator.dupe(u8, section);
        errdefer allocator.free(owned_section);
        const owned_key = try allocator.dupe(u8, key);
        errdefer allocator.free(owned_key);
        const value = try allocator.alloc(u8, length);
        decodeValue(source, value);
        return .{ .section = owned_section, .key = owned_key, .value = value };
    }

    fn deinit(entry: Entry, allocator: *Bump) void {
        allocator.free(entry.value);
        allocator.free(entry.key);
        allocator.free(entry.section);
    }
};

const Entries = struct {
    storage: []Entry = &.{},
    len: usize = 0,

    fn items(self: Entries) []const Entry {
        return self.storage[0..self.len];
    }

    fn allocate(allocator: *Bump, capacity: usize) Allocator.Error![]Entry {
        if (capacity > allocation_limit / @sizeOf(Entry)) return error.OutOfMemory;
        return allocator.alloc(Entry, capacity);
    }

    fn append(self: *Entries, allocator: *Bump, entry: Entry) Allocator.Error!void {
        if (self.len == self.storage.len) {
            const capacity = self.storage.len;
            const needed = self.len + 1;
            const target = if (capacity >= 2 and capacity <= std.math.maxInt(usize) / 2)
                capacity * 2
            else
                needed;
            const fresh = allocate(allocator, target) catch |err|
                if (target != needed) try allocate(allocator, needed) else return err;
            @memcpy(fresh[0..self.len], self.items());
            allocator.free(self.storage);
            self.storage = fresh;
        }
        self.storage[self.len] = entry;
        self.len += 1;
    }

    fn deinit(self: Entries, allocator: *Bump) void {
        for (self.items()) |entry| entry.deinit(allocator);
        allocator.free(self.storage);
    }
};

// Chain element: owned composite key (section, NUL, key) and the source index.
const Slot = struct { composite: []u8, index: usize, allocation_padding: usize = 0 };
const Bucket = struct {
    slots: []Slot = &.{},
    len: usize = 0,

    fn allocate(allocator: *Bump, capacity: usize) Allocator.Error![]Slot {
        if (capacity > allocation_limit / @sizeOf(Slot)) return error.OutOfMemory;
        return allocator.alloc(Slot, capacity);
    }

    fn reserve(self: *Bucket, allocator: *Bump, capacity: usize) Allocator.Error!void {
        if (capacity <= self.slots.len) return;
        const fresh = try allocate(allocator, capacity);
        @memcpy(fresh[0..self.len], self.slots[0..self.len]);
        allocator.free(self.slots);
        self.slots = fresh;
    }

    fn grow(self: *Bucket, allocator: *Bump) Allocator.Error!void {
        const capacity = self.slots.len;
        const needed = self.len + 1;
        var target = if (capacity < 4)
            @as(usize, 4)
        else if (capacity <= allocation_limit / @sizeOf(Slot) / 2)
            capacity * 2
        else
            needed;
        if (target < needed) target = needed;
        const fresh = allocate(allocator, target) catch |err|
            if (target != needed) try allocate(allocator, needed) else return err;
        @memcpy(fresh[0..self.len], self.slots[0..self.len]);
        allocator.free(self.slots);
        self.slots = fresh;
    }
};

const Index = struct {
    buckets: []Bucket,
    active: usize,
    count: usize,
    initialized: usize,

    // Map.new_in: on failure every carve made so far is released.
    fn init(allocator: *Bump, size: usize) Allocator.Error!Index {
        const buckets = try allocator.alloc(Bucket, size);
        var index: Index = .{ .buckets=buckets, .active=size, .count=0, .initialized=0 };
        errdefer index.deinit(allocator);
        while (index.initialized < size) {
            const empty = try allocator.alloc(Slot, 0);
            index.buckets[index.initialized] = .{ .slots=empty };
            index.initialized += 1;
        }
        return index;
    }

    fn deinit(self: Index, allocator: *Bump) void {
        for (self.buckets[0..self.initialized]) |bucket| {
            for (bucket.slots[0..bucket.len]) |slot| allocator.free(slot.composite);
            allocator.free(bucket.slots);
        }
        allocator.free(self.buckets);
    }

    // Same reserve/scratch/move phases as core.map. Private successful carves
    // remain charged if later preparation fails.
    fn rehash(self: *Index, allocator: *Bump) void {
        const n = self.active;
        const doubled = n * 2;
        if (self.initialized < doubled) {
            if (self.buckets.len < doubled) {
                const fresh = allocator.alloc(Bucket, doubled) catch return;
                @memcpy(fresh[0..self.initialized], self.buckets[0..self.initialized]);
                allocator.free(self.buckets);
                self.buckets = fresh;
            }
            while (self.initialized < doubled) {
                const empty = allocator.alloc(Slot, 0) catch return;
                self.buckets[self.initialized] = .{ .slots=empty };
                self.initialized += 1;
            }
        }
        var longest: usize = 0;
        for (0..n) |i| {
            var moving: usize = 0;
            for (self.buckets[i].slots[0..self.buckets[i].len]) |item| {
                if (hashStep(7,item.composite) % doubled >= n) moving += 1;
            }
            self.buckets[i+n].reserve(allocator,moving) catch return;
            longest = @max(longest,self.buckets[i].len);
        }
        const scratch = allocator.alloc(Slot,longest) catch return;
        defer allocator.free(scratch);
        for (0..n) |i| {
            var used: usize = 0;
            while (self.buckets[i].len > 0) {
                self.buckets[i].len -= 1;
                scratch[used] = self.buckets[i].slots[self.buckets[i].len];
                used += 1;
            }
            while (used > 0) {
                used -= 1;
                const item = scratch[used];
                const target = hashStep(7,item.composite) % doubled;
                const destination = &self.buckets[target];
                std.debug.assert(destination.len < destination.slots.len);
                destination.slots[destination.len] = item;
                destination.len += 1;
            }
        }
        self.active = doubled;
    }
};

fn hashStep(seed: u64, data: []const u8) u64 {
    var hash = seed;
    for (data) |b| hash = (hash * 31 + b) % hash_modulus;
    return hash;
}

const Input = struct {
    storage: []u8,
    len: usize,
};

fn readInput(reader: *std.Io.Reader, allocator: Allocator) (Allocator.Error || std.Io.Reader.ShortError)!Input {
    var storage: []u8 = &.{};
    errdefer allocator.free(storage);
    var used: usize = 0;
    while (true) {
        const capacity = if (storage.len == 0) 4096 else 2 * storage.len;
        if (capacity > allocation_limit) {
            var extra: [1]u8 = undefined;
            if (try reader.readSliceShort(&extra) != 0) return error.OutOfMemory;
            return .{ .storage = storage, .len = used };
        }
        const next = try allocator.alloc(u8, capacity);
        @memcpy(next[0..used], storage[0..used]);
        allocator.free(storage);
        storage = next;
        const count = try reader.readSliceShort(storage[used..]);
        used += count;
        if (used != storage.len) return .{ .storage = storage, .len = used };
    }
}

fn syntax(at: usize, end: usize) Diagnostic {
    return .{ .kind = "syntax", .span = .{ .start = at, .end = @min(at + 1, end) } };
}

fn skipSpace(data: []const u8, start: usize, end: usize) usize {
    var at = start;
    while (at < end and (data[at] == ' ' or data[at] == '\t')) at += 1;
    return at;
}

fn nameStart(b: u8) bool {
    return (b >= 'A' and b <= 'Z') or (b >= 'a' and b <= 'z') or b == '_';
}

fn nameByte(b: u8) bool {
    return nameStart(b) or (b >= '0' and b <= '9') or b == '-';
}

// Zero marks an invalid escape; no supported escape decodes to zero.
fn unescape(b: u8) u8 {
    return switch (b) {
        '"', '\\' => b,
        'n' => '\n',
        'r' => '\r',
        't' => '\t',
        else => 0,
    };
}

fn scanValue(data: []const u8, name: Span, start: usize, end: usize) Line {
    var cursor = start;
    var length: usize = 0;
    while (cursor < end) : (cursor += 1) {
        const b = data[cursor];
        if (b == '"') {
            const trailing = skipSpace(data, cursor + 1, end);
            if (trailing < end) return .{ .invalid = syntax(trailing, end) };
            return .{ .pair = .{
                .name = name,
                .contents = .{ .start = start, .end = cursor },
                .decoded_length = length,
            } };
        }
        if (b == '\\') {
            const escape = cursor;
            cursor += 1;
            if (cursor == end or unescape(data[cursor]) == 0) return .{ .invalid = .{
                .kind = "invalid-escape",
                .span = .{ .start = escape, .end = @min(cursor + 1, end) },
            } };
        } else if (b < 32 or b == 127) {
            return .{ .invalid = syntax(cursor, end) };
        }
        length += 1;
    }
    return .{ .invalid = syntax(end, end) };
}

fn scanLine(data: []const u8, start: usize, end: usize) Line {
    const first = skipSpace(data, start, end);
    if (first == end or data[first] == '#') return .ignored;
    const header = data[first] == '[';
    const name_at = if (header) skipSpace(data, first + 1, end) else first;
    if (name_at == end or !nameStart(data[name_at])) return .{ .invalid = syntax(name_at, end) };
    var after = name_at + 1;
    while (after < end and nameByte(data[after])) after += 1;
    const name: Span = .{ .start = name_at, .end = after };
    const separator = skipSpace(data, after, end);
    if (header) {
        if (separator == end or data[separator] != ']') return .{ .invalid = syntax(separator, end) };
        const trailing = skipSpace(data, separator + 1, end);
        if (trailing < end) return .{ .invalid = syntax(trailing, end) };
        return .{ .section = name };
    }
    if (separator == end or data[separator] != '=') return .{ .invalid = syntax(separator, end) };
    const quote = skipSpace(data, separator + 1, end);
    if (quote == end or data[quote] != '"') return .{ .invalid = syntax(quote, end) };
    return scanValue(data, name, quote + 1, end);
}

fn decodeValue(source: []const u8, dest: []u8) void {
    var cursor: usize = 0;
    var written: usize = 0;
    while (cursor < source.len) {
        if (source[cursor] == '\\') {
            dest[written] = unescape(source[cursor+1]);
            cursor += 2;
        } else {
            dest[written] = source[cursor];
            cursor += 1;
        }
        written += 1;
    }
}

// Upper bound on Pair lines, as core.config_arena's pair_candidates counts them.
fn pairCandidates(data: []const u8) usize {
    var count: usize = 0;
    var at_line_start = true;
    for (data) |b| {
        if (at_line_start and (nameStart(b) or b == ' ' or b == '\t')) count += 1;
        at_line_start = b == '\n' or b == '\r';
    }
    return count;
}

// Unified's pre-sized request (half the candidates, 8..2^20), rounded up to a
// power of two as Map.new_in does.
fn indexBuckets(pairs: usize) usize {
    const needed = std.math.clamp(pairs / 2 + pairs % 2, initial_buckets, max_buckets);
    return std.math.ceilPowerOfTwoAssert(usize, needed);
}

fn parse(data: []const u8, allocator: *Bump) Allocator.Error!Result {
    if (!std.unicode.utf8ValidateSlice(data)) return .{ .invalid = .{
        .kind = "invalid-utf8",
        .span = .{ .start = 0, .end = data.len },
    } };
    var entries: Entries = .{ .storage=try allocator.alloc(Entry,0) };
    defer entries.deinit(allocator);
    // Pre-sized so parsing does not rehash; falls back to eight buckets.
    var index = Index.init(allocator, indexBuckets(pairCandidates(data))) catch try Index.init(allocator, initial_buckets);
    defer index.deinit(allocator);
    var section: []const u8 = &.{};
    var offset: usize = 0;
    while (offset < data.len) {
        const start = offset;
        while (offset < data.len and data[offset] != '\n' and data[offset] != '\r') offset += 1;
        const end = offset;
        if (offset < data.len) {
            if (data[offset] == '\r') {
                if (data.len - offset < 2 or data[offset + 1] != '\n') {
                    return .{ .invalid = syntax(offset, data.len) };
                }
                offset += 1;
            }
            offset += 1;
        }
        switch (scanLine(data, start, end)) {
            .ignored => {},
            .invalid => |problem| return .{ .invalid = problem },
            .section => |name| section = data[name.start..name.end],
            .pair => |pair| {
                const key = data[pair.name.start..pair.name.end];
                const temp = try allocator.alloc(u8, section.len + 1 + key.len);
                var temp_owned = true;
                defer if (temp_owned) allocator.free(temp);
                @memcpy(temp[0..section.len], section);
                temp[section.len] = 0;
                @memcpy(temp[section.len + 1 ..], key);
                // Map.add validates the composite before hashing; it is valid by construction.
                if (!std.unicode.utf8ValidateSlice(temp)) @panic("invalid composite");
                const hash = hashStep(7, temp);
                for (index.buckets[hash % index.active].slots[0..index.buckets[hash % index.active].len]) |prior| {
                    if (std.mem.eql(u8, prior.composite, temp)) {
                        return .{ .invalid = .{ .kind = "duplicate-key", .span = pair.name } };
                    }
                }
                if (index.count >= 2 * index.active and index.active < max_buckets) index.rehash(allocator);
                const bucket = &index.buckets[hashStep(7,temp) % index.active];
                const stored = try allocator.dupe(u8, temp);
                var stored_owned = true;
                errdefer if (stored_owned) allocator.free(stored);
                if (!std.unicode.utf8ValidateSlice(stored)) @panic("invalid stored key");
                if (bucket.len == bucket.slots.len) try bucket.grow(allocator);
                bucket.slots[bucket.len] = .{ .composite = stored, .index = entries.len };
                bucket.len += 1;
                index.count += 1;
                stored_owned = false;
                allocator.free(temp);
                temp_owned = false;
                const entry = try Entry.init(allocator, section, key, data[pair.contents.start..pair.contents.end], pair.decoded_length);
                errdefer entry.deinit(allocator);
                try entries.append(allocator, entry);
            },
        }
    }
    return .{ .ready = summarize(entries.items()) };
}

fn fold(seed: u32, data: []const u8) u32 {
    var digest = seed;
    for (data) |b| digest = (digest * 257 + b) % 65521;
    return digest * 257 % 65521;
}

fn summarize(entries: []const Entry) Report {
    var report: Report = .{ .entries = entries.len };
    for (entries) |row| {
        report.section_bytes += row.section.len;
        report.key_bytes += row.key.len;
        report.value_bytes += row.value.len;
        report.digest = fold(fold(fold(report.digest, row.section), row.key), row.value);
    }
    return report;
}

fn run(init: std.process.Init) (Allocator.Error || std.Io.Reader.ShortError)!Result {
    var buffer: [4096]u8 = undefined;
    var stdin = std.Io.File.stdin().readerStreaming(init.io, &buffer);
    const input = try readInput(&stdin.interface, init.gpa);
    defer init.gpa.free(input.storage);
    // The custom bump owns raw page backing. Generic Allocator alloc/free
    // splat undefined bytes in ReleaseSafe and would touch all 64 MiB twice.
    const raw = std.heap.page_allocator.rawAlloc(allocation_limit, .@"16", @returnAddress()) orelse return error.OutOfMemory;
    const storage: []align(16) u8 = @alignCast(raw[0..allocation_limit]);
    defer std.heap.page_allocator.rawFree(storage, .@"16", @returnAddress());
    var arena: Bump = .{ .storage=storage };
    defer std.debug.assert(arena.live == 0);
    return parse(input.storage[0..input.len], &arena);
}

pub fn main(init: std.process.Init) u8 {
    var buffer: [256]u8 = undefined;
    var stdout = std.Io.File.stdout().writerStreaming(init.io, &buffer);
    const out = &stdout.interface;
    const result = run(init) catch |err| {
        const message = switch (err) {
            error.OutOfMemory => "allocation failed",
            error.ReadFailed => "input read failed",
        };
        out.print("{s}\n", .{message}) catch {};
        out.flush() catch {};
        return 1;
    };
    const status: u8 = switch (result) {
        .ready => |report| success: {
            out.print("entries {d} section-bytes {d} key-bytes {d} value-bytes {d} digest {d}\n", .{
                report.entries, report.section_bytes, report.key_bytes, report.value_bytes, report.digest,
            }) catch {};
            break :success 0;
        },
        .invalid => |problem| failure: {
            out.print("error {s} bytes {d} {d}\n", .{ problem.kind, problem.span.start, problem.span.end }) catch {};
            break :failure 1;
        },
    };
    out.flush() catch {};
    return status;
}
