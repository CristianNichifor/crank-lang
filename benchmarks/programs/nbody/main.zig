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

const Body = struct { x: f64, y: f64, z: f64, vx: f64, vy: f64, vz: f64, mass: f64 };

const pi = 3.141592653589793;
const solar_mass = 4.0 * pi * pi;
const days_per_year = 365.24;

const initial = [5][7]f64{
    .{ 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0 },
    .{ 4.84143144246472090e+00, -1.16032004402742839e+00, -1.03622044471123109e-01, 1.66007664274403694e-03, 7.69901118419740425e-03, -6.90460016972063023e-05, 9.54791938424326609e-04 },
    .{ 8.34336671824457987e+00, 4.12479856412430479e+00, -4.03523417114321381e-01, -2.76742510726862411e-03, 4.99852801234917238e-03, 2.30417297573763929e-05, 2.85885980666130812e-04 },
    .{ 1.28943695621391310e+01, -1.51111514016986312e+01, -2.23307578892655734e-01, 2.96460137564761618e-03, 2.37847173959480950e-03, -2.96589568540237556e-05, 4.36624404335156298e-05 },
    .{ 1.53796971148509165e+01, -2.59193146099879641e+01, 1.79258772950371181e-01, 2.68067772490389322e-03, 1.62824170038242295e-03, -9.51592254519715870e-05, 5.15138902046611451e-05 },
};

fn system() [5]Body {
    var b: [5]Body = undefined;
    for (initial, 0..) |v, i| {
        b[i] = .{ .x = v[0], .y = v[1], .z = v[2], .vx = v[3] * days_per_year, .vy = v[4] * days_per_year, .vz = v[5] * days_per_year, .mass = v[6] * solar_mass };
    }
    var px: f64 = 0.0;
    var py: f64 = 0.0;
    var pz: f64 = 0.0;
    for (b) |q| {
        px += q.vx * q.mass;
        py += q.vy * q.mass;
        pz += q.vz * q.mass;
    }
    b[0].vx = -px / b[0].mass;
    b[0].vy = -py / b[0].mass;
    b[0].vz = -pz / b[0].mass;
    return b;
}

fn advance(b: *[5]Body, dt: f64) void {
    for (0..5) |i| {
        for (i + 1..5) |j| {
            const dx = b[i].x - b[j].x;
            const dy = b[i].y - b[j].y;
            const dz = b[i].z - b[j].z;
            const distance2 = dx * dx + dy * dy + dz * dz;
            const magnitude = dt / (distance2 * @sqrt(distance2));
            const mi = b[i].mass * magnitude;
            const mj = b[j].mass * magnitude;
            b[i].vx -= dx * mj;
            b[i].vy -= dy * mj;
            b[i].vz -= dz * mj;
            b[j].vx += dx * mi;
            b[j].vy += dy * mi;
            b[j].vz += dz * mi;
        }
    }
    for (b) |*body| {
        body.x += dt * body.vx;
        body.y += dt * body.vy;
        body.z += dt * body.vz;
    }
}

fn energy(b: *const [5]Body) i64 {
    var e: f64 = 0.0;
    for (0..5) |i| {
        e += 0.5 * b[i].mass * (b[i].vx * b[i].vx + b[i].vy * b[i].vy + b[i].vz * b[i].vz);
        for (i + 1..5) |j| {
            const dx = b[i].x - b[j].x;
            const dy = b[i].y - b[j].y;
            const dz = b[i].z - b[j].z;
            e -= b[i].mass * b[j].mass / @sqrt(dx * dx + dy * dy + dz * dz);
        }
    }
    return @intFromFloat(e * 1000000000.0);
}

pub fn main(init: std.process.Init) !u8 {
    var buffer: [256]u8 = undefined;
    var stdout = std.Io.File.stdout().writerStreaming(init.io, &buffer);
    const out = &stdout.interface;
    const data = readInput(init);
    defer if (data) |d| init.gpa.free(d);
    const n = if (data) |d| parseCount(d, 9, 100_000_000) else null;
    if (n == null) {
        try out.print("error\n", .{});
        try out.flush();
        return 1;
    }
    var b = system();
    const before = energy(&b);
    var step: i64 = 0;
    while (step < n.?) : (step += 1) advance(&b, 0.01);
    try out.print("{d} {d}\n", .{ before, energy(&b) });
    try out.flush();
    return 0;
}
