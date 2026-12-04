package main

import (
	"fmt"
	"io"
	"os"
)

const inputLimit = 1024 * 1024
const depthLimit = 32

type parser struct {
	data []byte
	pos  int
}

func (p *parser) peek() int {
	if p.pos == len(p.data) {
		return -1
	}
	return int(p.data[p.pos])
}

func (p *parser) skipSpace() {
	for {
		switch p.peek() {
		case ' ', '\t', '\r':
			p.pos++
		default:
			return
		}
	}
}

func checked(v int64) (int32, bool) {
	if v < -2147483648 || v > 2147483647 {
		return 0, false
	}
	return int32(v), true
}

func (p *parser) expression(depth int) (int32, bool) {
	var total, term int32
	var subtract, multiply bool
	for {
		p.skipSpace()
		negatives := 0
		for p.peek() == '-' {
			negatives++
			if depth+negatives > depthLimit {
				return 0, false
			}
			p.pos++
			p.skipSpace()
		}
		var value int32
		var ok bool
		if p.peek() == '(' {
			if depth+negatives >= depthLimit {
				return 0, false
			}
			p.pos++
			value, ok = p.expression(depth + negatives + 1)
			if !ok || p.peek() != ')' {
				return 0, false
			}
			p.pos++
		} else {
			c := p.peek()
			if c < '0' || c > '9' {
				return 0, false
			}
			for c >= '0' && c <= '9' {
				value, ok = checked(int64(value)*10 + int64(c-'0'))
				if !ok {
					return 0, false
				}
				p.pos++
				c = p.peek()
			}
		}
		if negatives > 0 && value == -2147483648 {
			return 0, false
		}
		if negatives%2 == 1 {
			value = -value
		}
		if multiply {
			term, ok = checked(int64(term) * int64(value))
			if !ok {
				return 0, false
			}
		} else {
			term = value
		}
		p.skipSpace()
		c := p.peek()
		multiply = c == '*'
		if !multiply {
			result := int64(total)
			if subtract {
				result -= int64(term)
			} else {
				result += int64(term)
			}
			total, ok = checked(result)
			if !ok {
				return 0, false
			}
			if c == -1 || c == '\n' || c == ')' {
				return total, true
			}
			subtract = c == '-'
			if !subtract && c != '+' {
				return 0, false
			}
		}
		p.pos++
	}
}

func (p *parser) evaluate() (int32, int32, bool) {
	var count, sum int32
	for {
		p.skipSpace()
		if p.peek() == -1 {
			break
		}
		if p.peek() != '\n' {
			value, ok := p.expression(0)
			if !ok {
				return 0, 0, false
			}
			sum, ok = checked(int64(sum) + int64(value))
			if !ok {
				return 0, 0, false
			}
			count++
			if p.peek() == -1 {
				break
			}
			if p.peek() != '\n' {
				return 0, 0, false
			}
		}
		p.pos++
	}
	return count, sum, true
}

func main() {
	data, err := io.ReadAll(io.LimitReader(os.Stdin, inputLimit+1))
	if err == nil && len(data) <= inputLimit {
		p := parser{data: data}
		if count, sum, ok := p.evaluate(); ok {
			fmt.Printf("%d %d\n", count, sum)
			return
		}
	}
	fmt.Println("error")
	os.Exit(1)
}
