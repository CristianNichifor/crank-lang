package main

import (
	"bytes"
	"fmt"
	"io"
	"os"
)

func checksum(data []byte) uint64 {
	var sum uint64
	for _, b := range data {
		sum += uint64(b)
	}
	return sum
}

func main() {
	data, err := io.ReadAll(os.Stdin)
	if err != nil {
		os.Exit(1)
	}
	var matched, missing, leftBytes, rightBytes, leftSum, rightSum uint64
	// A final LF leaves one more empty line, which also lacks a separator.
	for line := range bytes.SplitSeq(data, []byte{'\n'}) {
		left, right, found := bytes.Cut(line, []byte{'='})
		if !found {
			missing++
			continue
		}
		matched++
		leftBytes += uint64(len(left))
		rightBytes += uint64(len(right))
		leftSum += checksum(left)
		rightSum += checksum(right)
	}
	fmt.Println(matched, missing, leftBytes, rightBytes, leftSum, rightSum)
}
