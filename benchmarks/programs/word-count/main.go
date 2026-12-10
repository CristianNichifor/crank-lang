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

func space(b byte) bool { return b == ' ' || b == '\n' || b == '\t' || b == '\r' }

func main() {
	data, ok := readInput()
	if !ok {
		fmt.Println("error")
		os.Exit(1)
	}
	counts := make(map[string]uint32, 1024)
	var words, squares uint64
	var most uint32
	for pos := 0; pos < len(data); {
		for pos < len(data) && space(data[pos]) {
			pos++
		}
		start := pos
		for pos < len(data) && !space(data[pos]) {
			if data[pos] < 33 || data[pos] > 126 {
				fmt.Println("error")
				os.Exit(1)
			}
			pos++
		}
		if pos == start {
			continue
		}
		key := data[start:pos]
		seen := counts[string(key)] + 1
		counts[string(key)] = seen
		words++
		squares += 2*uint64(seen) - 1
		most = max(most, seen)
	}
	fmt.Printf("words %d distinct %d max %d squares %d\n", words, len(counts), most, squares)
}
