import math;
import os;

// Read one byte past any valid count, including its optional LF.
fn read_count() -> i64 {
    var input: u8[>..] = [];
    if !read_stdin(input, 11) { return -1; }
    var end = input.len;
    if end == 0 { return -1; }
    if input[end - 1] == 10 { end -= 1; }
    if end == 0 || end > 9 { return -1; }

    var count: i64 = 0;
    for i in end {
        let byte = input[i];
        if byte < 48 || byte > 57 { return -1; }
        let digit: i64 = byte - 48;
        count = count * 10 + digit;
    }
    if count > 100000000 { return -1; }
    return count;
}

struct Body { x: f64, y: f64, z: f64, vx: f64, vy: f64, vz: f64, mass: f64 }

fn setup() -> Body[5] {
    var b: Body[5] = [
        Body { 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0 },
        Body { 4.84143144246472090e+00, -1.16032004402742839e+00, -1.03622044471123109e-01,
               1.66007664274403694e-03, 7.69901118419740425e-03, -6.90460016972063023e-05,
               9.54791938424326609e-04 },
        Body { 8.34336671824457987e+00, 4.12479856412430479e+00, -4.03523417114321381e-01,
               -2.76742510726862411e-03, 4.99852801234917238e-03, 2.30417297573763929e-05,
               2.85885980666130812e-04 },
        Body { 1.28943695621391310e+01, -1.51111514016986312e+01, -2.23307578892655734e-01,
               2.96460137564761618e-03, 2.37847173959480950e-03, -2.96589568540237556e-05,
               4.36624404335156298e-05 },
        Body { 1.53796971148509165e+01, -2.59193146099879641e+01, 1.79258772950371181e-01,
               2.68067772490389322e-03, 1.62824170038242295e-03, -9.51592254519715870e-05,
               5.15138902046611451e-05 }
    ];
    let solar_mass = 4.0 * PI * PI;
    for i in 5 {
        b[i].vx *= 365.24;
        b[i].vy *= 365.24;
        b[i].vz *= 365.24;
        b[i].mass *= solar_mass;
    }
    var px = 0.0;
    var py = 0.0;
    var pz = 0.0;
    for i in 5 {
        px += b[i].vx * b[i].mass;
        py += b[i].vy * b[i].mass;
        pz += b[i].vz * b[i].mass;
    }
    b[0].vx = -px / b[0].mass;
    b[0].vy = -py / b[0].mass;
    b[0].vz = -pz / b[0].mass;
    return b;
}

fn advance(b: Body[5]&, dt: f64) {
    for i in 5 {
        for j in (i + 1)..5 {
            let dx = b[i].x - b[j].x;
            let dy = b[i].y - b[j].y;
            let dz = b[i].z - b[j].z;
            let distance2 = dx * dx + dy * dy + dz * dz;
            let magnitude = dt / (distance2 * sqrt(distance2));
            let mi = b[i].mass * magnitude;
            let mj = b[j].mass * magnitude;
            b[i].vx -= dx * mj;
            b[i].vy -= dy * mj;
            b[i].vz -= dz * mj;
            b[j].vx += dx * mi;
            b[j].vy += dy * mi;
            b[j].vz += dz * mi;
        }
    }
    for i in 5 {
        b[i].x += dt * b[i].vx;
        b[i].y += dt * b[i].vy;
        b[i].z += dt * b[i].vz;
    }
}

fn energy(b: Body[5]&) -> i64 {
    var e = 0.0;
    for i in 5 {
        let a = b[i];
        e += 0.5 * a.mass * (a.vx * a.vx + a.vy * a.vy + a.vz * a.vz);
        for j in (i + 1)..5 {
            let dx = a.x - b[j].x;
            let dy = a.y - b[j].y;
            let dz = a.z - b[j].z;
            e -= a.mass * b[j].mass / sqrt(dx * dx + dy * dy + dz * dz);
        }
    }
    return (e * 1000000000.0) as! i64;
}

fn main() {
    let steps = read_count();
    if steps < 0 {
        print("error");
        exit(1);
    }
    var bodies = setup();
    let before = energy(bodies);
    for step in steps {
        advance(bodies, 0.01);
    }
    print(before, " ", energy(bodies));
}
