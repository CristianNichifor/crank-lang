package main

import (
	"fmt"
	"io"
	"os"
)

const inputLimit = 64 * 1024 * 1024

func readInput() ([]byte, bool) {
	data, err := io.ReadAll(io.LimitReader(os.Stdin, inputLimit+1))
	return data, err == nil && len(data) <= inputLimit
}

func fail() {
	fmt.Println("error")
	os.Exit(1)
}

// parse reads LF-separated pieces of 1..10 ASCII digits that fit in u32; a
// final LF ends the last piece instead of opening one.
func parse(data []byte) ([]uint32, bool) {
	count := 0
	for _, b := range data {
		if b == '\n' {
			count++
		}
	}
	if len(data) > 0 && data[len(data)-1] != '\n' {
		count++
	}
	values := make([]uint32, 0, count)
	for pos := 0; pos < len(data); pos++ {
		start := pos
		var n uint64
		for ; pos < len(data) && data[pos] != '\n'; pos++ {
			if data[pos] < '0' || data[pos] > '9' || pos-start == 10 {
				return nil, false
			}
			n = n*10 + uint64(data[pos]-'0')
		}
		if pos == start || n > 4294967295 {
			return nil, false
		}
		values = append(values, uint32(n))
	}
	return values, true
}

func radixPass(source, target []uint32, shift uint) {
	var counts [256]int
	for _, v := range source {
		counts[(v>>shift)&255]++
	}
	total := 0
	for d, count := range counts {
		counts[d] = total
		total += count
	}
	for _, v := range source {
		bucket := (v >> shift) & 255
		target[counts[bucket]] = v
		counts[bucket]++
	}
}

func main() {
	data, ok := readInput()
	if !ok {
		fail()
	}
	values, ok := parse(data)
	if !ok {
		fail()
	}
	scratch := make([]uint32, len(values))
	radixPass(values, scratch, 0)
	radixPass(scratch, values, 8)
	radixPass(values, scratch, 16)
	radixPass(scratch, values, 24)
	var distinct, digest uint64
	for i, v := range values {
		if i == 0 || v != values[i-1] {
			distinct++
			digest = (digest*31 + uint64(v)) % 1000000007
		}
	}
	var low, high uint32
	if len(values) > 0 {
		low, high = values[0], values[len(values)-1]
	}
	fmt.Printf("count %d distinct %d min %d max %d digest %d\n", len(values), distinct, low, high, digest)
}
