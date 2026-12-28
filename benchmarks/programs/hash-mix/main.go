package main

import (
	"fmt"
	"io"
	"math/bits"
	"os"
)

func rounds() (uint64, bool) {
	data, err := io.ReadAll(io.LimitReader(os.Stdin, 16))
	if len(data) > 0 && data[len(data)-1] == '\n' {
		data = data[:len(data)-1]
	}
	if err != nil || len(data) == 0 || len(data) > 9 {
		return 0, false
	}
	var n uint64
	for _, b := range data {
		if b < '0' || b > '9' {
			return 0, false
		}
		n = n*10 + uint64(b-'0')
	}
	return n, n <= 100000000
}

func main() {
	n, ok := rounds()
	if !ok {
		fmt.Println("error")
		os.Exit(1)
	}
	fnv64 := uint64(14695981039346656037)
	fnv32 := uint32(2166136261)
	var h64 uint64
	var h32 uint32
	for i := uint64(0); i < n; i++ {
		b := i & 255
		fnv64 = (fnv64 ^ b) * 1099511628211
		fnv32 = (fnv32 ^ uint32(b)) * 16777619
		h64 = bits.RotateLeft64(h64+i*14029467366897019727, 31) * 11400714785074694791
		h32 = bits.RotateLeft32(h32+uint32(i)*2246822519, 13) * 2654435761
	}
	fmt.Println(fnv64, fnv32, h64, h32)
}
