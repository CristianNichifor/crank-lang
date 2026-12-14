const std = @import("std");

const input_limit = 64 * 1024 * 1024;

fn readInput(init: std.process.Init) ?[]u8 {
    var buffer: [4096]u8 = undefined;
    var stdin = std.Io.File.stdin().readerStreaming(init.io, &buffer);
    return stdin.interface.allocRemaining(init.gpa, .limited(input_limit)) catch null;
}

/// Decimal digits with one optional trailing LF, at most `limit`.
fn parseCount(input: []const u8, max_digits: usize, limit: i64) ?i64 {
    const digits = if (std.mem.endsWith(u8, input, "\n")) input[0 .. input.len - 1] else input;
    if (digits.len == 0 or digits.len > max_digits) return null;
    var n: i64 = 0;
    for (digits) |byte| {
        if (byte < '0' or byte > '9') return null;
        n = n * 10 + (byte - '0');
    }
    return if (n <= limit) n else null;
}

/// Index arena: one allocation per tree, preorder nodes, child 0 means none.
/// The links are 32-bit, as the ids of a slab in main.crk.
const Node = struct { left: u32, right: u32 };
const Tree = struct { nodes: []Node, len: usize = 0 };

fn build(t: *Tree, depth: i32) u32 {
    const index: u32 = @intCast(t.len);
    t.len += 1;
    t.nodes[index] = .{ .left = 0, .right = 0 };
    if (depth > 0) {
        const left = build(t, depth - 1);
        const right = build(t, depth - 1);
        t.nodes[index] = .{ .left = left, .right = right };
    }
    return index;
}

fn check(nodes: []const Node, index: u32) i64 {
    const node = nodes[index];
    if (node.left == 0) return 1;
    return 1 + check(nodes, node.left) + check(nodes, node.right);
}

fn arena(gpa: std.mem.Allocator, depth: i32) !Tree {
    return .{ .nodes = try gpa.alloc(Node, (@as(usize, 1) << @intCast(depth + 1)) - 1) };
}

fn treeCheck(gpa: std.mem.Allocator, depth: i32) !i64 {
    var t = try arena(gpa, depth);
    defer gpa.free(t.nodes);
    const root = build(&t, depth);
    return check(t.nodes, root);
}

pub fn main(init: std.process.Init) !u8 {
    var buffer: [256]u8 = undefined;
    var stdout = std.Io.File.stdout().writerStreaming(init.io, &buffer);
    const out = &stdout.interface;
    const gpa = init.gpa;
    const data = readInput(init);
    defer if (data) |d| gpa.free(d);
    const parsed = if (data) |d| parseCount(d, 2, 20) else null;
    if (parsed == null or parsed.? < 4) {
        try out.print("error\n", .{});
        try out.flush();
        return 1;
    }
    const n: i32 = @intCast(parsed.?);
    try out.print("stretch tree of depth {d} check {d}\n", .{ n + 1, try treeCheck(gpa, n + 1) });
    var long_lived = try arena(gpa, n);
    defer gpa.free(long_lived.nodes);
    const long_root = build(&long_lived, n);
    var depth: i32 = 4;
    while (depth <= n) : (depth += 2) {
        const iterations = @as(i32, 1) << @intCast(n - depth + 4);
        var total: i64 = 0;
        var i: i32 = 0;
        while (i < iterations) : (i += 1) total += try treeCheck(gpa, depth);
        try out.print("{d} trees of depth {d} check {d}\n", .{ iterations, depth, total });
    }
    try out.print("long lived tree of depth {d} check {d}\n", .{ n, check(long_lived.nodes, long_root) });
    try out.flush();
    return 0;
}
