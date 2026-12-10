package main

import (
	"fmt"
	"io"
	"os"
)

const (
	inputLimit = 64 * 1024 * 1024
	keyLimit   = 16
)

func readInput() ([]byte, bool) {
	data, err := io.ReadAll(io.LimitReader(os.Stdin, inputLimit+1))
	return data, err == nil && len(data) <= inputLimit
}

func keyByte(b byte) bool { return (b >= 'a' && b <= 'z') || (b >= '0' && b <= '9') || b == '_' }

func fail() {
	fmt.Println("error")
	os.Exit(1)
}

type group struct{ count, sum uint64 }

func main() {
	data, ok := readInput()
	if !ok {
		fail()
	}
	groups := make(map[string]*group, 1024)
	var rows, total, top, squares uint64
	for pos := 0; pos < len(data); {
		start := pos
		for pos < len(data) && pos-start <= keyLimit && keyByte(data[pos]) {
			pos++
		}
		key := data[start:pos]
		if len(key) == 0 || len(key) > keyLimit || pos == len(data) || data[pos] != ',' {
			fail()
		}
		pos++
		digits := 0
		var value uint64
		for pos < len(data) && data[pos] != '\n' {
			if data[pos] < '0' || data[pos] > '9' || digits == 10 {
				fail()
			}
			value = value*10 + uint64(data[pos]-'0')
			digits++
			pos++
		}
		if digits == 0 || value > 4294967295 {
			fail()
		}
		if pos < len(data) {
			pos++
		}
		g := groups[string(key)]
		if g == nil {
			g = &group{}
			groups[string(key)] = g
		}
		g.count++
		g.sum += value
		rows++
		total += value
		squares += 2*g.count - 1
		top = max(top, g.sum)
	}
	fmt.Printf("rows %d groups %d total %d top %d squares %d\n", rows, len(groups), total, top, squares)
}
