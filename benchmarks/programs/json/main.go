package main

import (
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

// stats walks the input by recursive descent; every method reports false on invalid input.
type stats struct {
	data                                                      []byte
	pos                                                       int
	objects, arrays, strings, chars, numbers, literals, depth uint64
	sum                                                       int64
}

func space(b byte) bool { return b == ' ' || b == '\n' || b == '\t' || b == '\r' }
func digit(b byte) bool { return b >= '0' && b <= '9' }

func (s *stats) skip() {
	for s.pos < len(s.data) && space(s.data[s.pos]) {
		s.pos++
	}
}

func (s *stats) expect(b byte) bool {
	if s.pos >= len(s.data) || s.data[s.pos] != b {
		return false
	}
	s.pos++
	return true
}

func escape(b byte) bool {
	return b == '"' || b == '\\' || b == '/' || b == 'b' || b == 'f' || b == 'n' || b == 'r' || b == 't'
}

// string starts at the opening quote.
func (s *stats) string() bool {
	pos := s.pos + 1
	var count uint64
	for {
		if pos >= len(s.data) {
			return false
		}
		b := s.data[pos]
		if b == '"' {
			break
		}
		if b == '\\' {
			pos++
			if pos >= len(s.data) || !escape(s.data[pos]) {
				return false
			}
		} else if b < 32 || b > 126 {
			return false
		}
		pos++
		count++
	}
	s.pos = pos + 1
	s.strings++
	s.chars += count
	return true
}

func (s *stats) number() bool {
	pos := s.pos
	negative := s.data[pos] == '-'
	if negative {
		pos++
	}
	start := pos
	var n int64
	if pos < len(s.data) && s.data[pos] == '0' {
		pos++
	} else {
		for pos < len(s.data) && digit(s.data[pos]) {
			if pos-start == 18 {
				return false
			}
			n = n*10 + int64(s.data[pos]-'0')
			pos++
		}
	}
	if pos == start {
		return false
	}
	if negative {
		n = -n
	}
	if (n > 0 && s.sum > math.MaxInt64-n) || (n < 0 && s.sum < math.MinInt64-n) {
		return false
	}
	s.sum += n
	s.numbers++
	s.pos = pos
	return true
}

func (s *stats) enter(depth uint64) bool {
	if depth > 64 {
		return false
	}
	s.depth = max(s.depth, depth)
	s.pos++
	s.skip()
	return true
}

// separator follows a member or element: 1 for a comma, 0 for the closing byte, -1 otherwise.
func (s *stats) separator(close byte) int {
	s.skip()
	if s.pos >= len(s.data) {
		return -1
	}
	b := s.data[s.pos]
	s.pos++
	if b == ',' {
		s.skip()
		return 1
	}
	if b == close {
		return 0
	}
	return -1
}

func (s *stats) object(depth uint64) bool {
	if !s.enter(depth) {
		return false
	}
	s.objects++
	if s.pos < len(s.data) && s.data[s.pos] == '}' {
		s.pos++
		return true
	}
	more := 1
	for more == 1 {
		if s.pos >= len(s.data) || s.data[s.pos] != '"' || !s.string() {
			return false
		}
		s.skip()
		if !s.expect(':') {
			return false
		}
		s.skip()
		if !s.value(depth) {
			return false
		}
		more = s.separator('}')
	}
	return more == 0
}

func (s *stats) array(depth uint64) bool {
	if !s.enter(depth) {
		return false
	}
	s.arrays++
	if s.pos < len(s.data) && s.data[s.pos] == ']' {
		s.pos++
		return true
	}
	more := 1
	for more == 1 {
		if !s.value(depth) {
			return false
		}
		more = s.separator(']')
	}
	return more == 0
}

func (s *stats) literal(rest string) bool {
	s.pos++
	for i := 0; i < len(rest); i++ {
		if !s.expect(rest[i]) {
			return false
		}
	}
	s.literals++
	return true
}

func (s *stats) value(depth uint64) bool {
	if s.pos >= len(s.data) {
		return false
	}
	switch b := s.data[s.pos]; {
	case b == '{':
		return s.object(depth + 1)
	case b == '[':
		return s.array(depth + 1)
	case b == '"':
		return s.string()
	case b == '-' || digit(b):
		return s.number()
	case b == 't':
		return s.literal("rue")
	case b == 'n':
		return s.literal("ull")
	case b == 'f':
		return s.literal("alse")
	}
	return false
}

func main() {
	data, ok := readInput()
	s := stats{data: data}
	if ok {
		s.skip()
		ok = s.value(0)
		s.skip()
		ok = ok && s.pos == len(data)
	}
	if !ok {
		fmt.Println("error")
		os.Exit(1)
	}
	fmt.Printf("objects %d arrays %d strings %d chars %d numbers %d sum %d literals %d depth %d\n",
		s.objects, s.arrays, s.strings, s.chars, s.numbers, s.sum, s.literals, s.depth)
}
