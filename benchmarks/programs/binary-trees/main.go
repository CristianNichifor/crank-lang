package main

import (
	"bytes"
	"fmt"
	"io"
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

// node is one entry of a per-tree index arena; child 0 means none. The links are
// 32-bit, as the ids of a slab in main.crk.
type node struct{ left, right uint32 }

func build(nodes *[]node, depth int) uint32 {
	index := uint32(len(*nodes))
	*nodes = append(*nodes, node{})
	if depth > 0 {
		left := build(nodes, depth-1)
		right := build(nodes, depth-1)
		(*nodes)[index] = node{left, right}
	}
	return index
}

func check(nodes []node, index uint32) int64 {
	n := nodes[index]
	if n.left == 0 {
		return 1
	}
	return 1 + check(nodes, n.left) + check(nodes, n.right)
}

func arena(depth int) []node { return make([]node, 0, (1<<(depth+1))-1) }

func treeCheck(depth int) int64 {
	nodes := arena(depth)
	root := build(&nodes, depth)
	return check(nodes, root)
}

func main() {
	data, ok := readInput()
	parsed, valid := parseCount(data, 2, 20)
	if !ok || !valid || parsed < 4 {
		fail()
	}
	n := int(parsed)
	fmt.Println("stretch tree of depth", n+1, "check", treeCheck(n+1))
	longLived := arena(n)
	longRoot := build(&longLived, n)
	for depth := 4; depth <= n; depth += 2 {
		iterations := int32(1) << (n - depth + 4)
		var total int64
		for i := int32(0); i < iterations; i++ {
			total += treeCheck(depth)
		}
		fmt.Println(iterations, "trees of depth", depth, "check", total)
	}
	fmt.Println("long lived tree of depth", n, "check", check(longLived, longRoot))
}
