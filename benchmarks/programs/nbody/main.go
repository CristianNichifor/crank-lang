package main

import (
	"bytes"
	"fmt"
	"io"
	"math"
	"os"
)

const inputLimit = 64 * 1024 * 1024

func readInput() ([]byte, bool) {
	data, err := io.ReadAll(io.LimitReader(os.Stdin, inputLimit+1))
	return data, err == nil && len(data) <= inputLimit
}

// parseCount accepts decimal digits with one optional trailing LF, at most limit.
func parseCount(data []byte, maxDigits int, limit int64) (int64, bool) {
	data = bytes.TrimSuffix(data, []byte("\n"))
	if len(data) == 0 || len(data) > maxDigits {
		return 0, false
	}
	var n int64
	for _, b := range data {
		if b < '0' || b > '9' {
			return 0, false
		}
		n = n*10 + int64(b-'0')
	}
	return n, n <= limit
}

func fail() {
	fmt.Println("error")
	os.Exit(1)
}

type body struct{ x, y, z, vx, vy, vz, mass float64 }

const (
	solarMass   = 4.0 * 3.141592653589793 * 3.141592653589793
	daysPerYear = 365.24
)

var initial = [5][7]float64{
	{0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0},
	{4.84143144246472090e+00, -1.16032004402742839e+00, -1.03622044471123109e-01, 1.66007664274403694e-03, 7.69901118419740425e-03, -6.90460016972063023e-05, 9.54791938424326609e-04},
	{8.34336671824457987e+00, 4.12479856412430479e+00, -4.03523417114321381e-01, -2.76742510726862411e-03, 4.99852801234917238e-03, 2.30417297573763929e-05, 2.85885980666130812e-04},
	{1.28943695621391310e+01, -1.51111514016986312e+01, -2.23307578892655734e-01, 2.96460137564761618e-03, 2.37847173959480950e-03, -2.96589568540237556e-05, 4.36624404335156298e-05},
	{1.53796971148509165e+01, -2.59193146099879641e+01, 1.79258772950371181e-01, 2.68067772490389322e-03, 1.62824170038242295e-03, -9.51592254519715870e-05, 5.15138902046611451e-05},
}

func system() [5]body {
	var b [5]body
	for i, v := range initial {
		b[i] = body{v[0], v[1], v[2], v[3] * daysPerYear, v[4] * daysPerYear, v[5] * daysPerYear, v[6] * solarMass}
	}
	var px, py, pz float64
	for _, q := range b {
		px += q.vx * q.mass
		py += q.vy * q.mass
		pz += q.vz * q.mass
	}
	b[0].vx = -px / b[0].mass
	b[0].vy = -py / b[0].mass
	b[0].vz = -pz / b[0].mass
	return b
}

func advance(b *[5]body, dt float64) {
	for i := 0; i < 5; i++ {
		for j := i + 1; j < 5; j++ {
			dx := b[i].x - b[j].x
			dy := b[i].y - b[j].y
			dz := b[i].z - b[j].z
			distance2 := dx*dx + dy*dy + dz*dz
			magnitude := dt / (distance2 * math.Sqrt(distance2))
			mi := b[i].mass * magnitude
			mj := b[j].mass * magnitude
			b[i].vx -= dx * mj
			b[i].vy -= dy * mj
			b[i].vz -= dz * mj
			b[j].vx += dx * mi
			b[j].vy += dy * mi
			b[j].vz += dz * mi
		}
	}
	for i := range b {
		b[i].x += dt * b[i].vx
		b[i].y += dt * b[i].vy
		b[i].z += dt * b[i].vz
	}
}

func energy(b *[5]body) int64 {
	e := 0.0
	for i := 0; i < 5; i++ {
		e += 0.5 * b[i].mass * (b[i].vx*b[i].vx + b[i].vy*b[i].vy + b[i].vz*b[i].vz)
		for j := i + 1; j < 5; j++ {
			dx := b[i].x - b[j].x
			dy := b[i].y - b[j].y
			dz := b[i].z - b[j].z
			e -= b[i].mass * b[j].mass / math.Sqrt(dx*dx+dy*dy+dz*dz)
		}
	}
	return int64(e * 1000000000.0)
}

func main() {
	data, ok := readInput()
	n, valid := parseCount(data, 9, 100000000)
	if !ok || !valid {
		fail()
	}
	b := system()
	before := energy(&b)
	for step := int64(0); step < n; step++ {
		advance(&b, 0.01)
	}
	fmt.Println(before, energy(&b))
}
