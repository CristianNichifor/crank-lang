// The stdin and text-diagnostic path of applications/config_check.
// Scan in source order so duplicate keys and errors before a syntax fault survive.
package main

import (
	"bytes"
	"fmt"
	"io"
	"os"
	"unicode/utf16"
	"unicode/utf8"
)

const (
	inputLimit = 4 * 1024 * 1024
	keyLimit   = 256
)

type field struct {
	name, kind string
	low, high  int
	required   bool
}

var root = []field{
	{"name", "a string", 1, 64, true},
	{"port", "an integer", 1, 65535, true},
	{"workers", "an integer", 1, 256, false},
	{"debug", "true or false", 0, 0, false},
	{"tags", "a list of strings", 0, 8, false},
	{"limits", "an object", 0, 0, true},
}

var limits = []field{
	{"memory", "an integer", 1, 1048576, true},
	{"timeout", "an integer", 0, 3600, false},
}

var document = field{"document", "an object", 0, 0, true}
var tag = field{"tag", "a string", 1, 32, true}

type checker struct {
	data                 []byte
	pos, line, lineStart int
	key                  []byte
	problems             int
	output               bytes.Buffer
}

// Only syntax failures and the diagnostic limit unwind the recursive parser.
type stopped struct{}

func (c *checker) write(at int, why string) {
	column := 1
	for _, b := range c.data[c.lineStart:at] {
		if utf8.RuneStart(b) {
			column++
		}
	}
	fmt.Fprintf(&c.output, "%d:%d: %s\n", c.line, column, why)
	c.problems++
}

func (c *checker) stop(at int, why string) {
	c.write(at, why)
	panic(stopped{})
}

func (c *checker) report(at int, why string) {
	if c.problems == 100 {
		c.stop(at, "too many problems, giving up")
	}
	c.write(at, why)
}

func (c *checker) space() {
	for c.pos < len(c.data) {
		switch c.data[c.pos] {
		case '\n':
			c.line++
			c.lineStart = c.pos + 1
		case ' ', '\t', '\r':
		default:
			return
		}
		c.pos++
	}
}

func (c *checker) peek() byte {
	if c.pos == len(c.data) {
		c.stop(c.pos, "unexpected end of input")
	}
	return c.data[c.pos]
}

func (c *checker) take(b byte) bool {
	if c.pos < len(c.data) && c.data[c.pos] == b {
		c.pos++
		return true
	}
	return false
}

func (c *checker) hex4(at int) rune {
	var code rune
	for i := 0; i < 4; i++ {
		b := c.peek()
		code *= 16
		switch {
		case '0' <= b && b <= '9':
			code += rune(b - '0')
		case 'a' <= b && b <= 'f':
			code += rune(b-'a') + 10
		case 'A' <= b && b <= 'F':
			code += rune(b-'A') + 10
		default:
			c.stop(at, "invalid \\u escape")
		}
		c.pos++
	}
	return code
}

func (c *checker) escape() rune {
	at := c.pos
	c.pos++
	b := c.peek()
	c.pos++
	switch b {
	case '"', '\\', '/':
		return rune(b)
	case 'b':
		return '\b'
	case 'f':
		return '\f'
	case 'n':
		return '\n'
	case 'r':
		return '\r'
	case 't':
		return '\t'
	case 'u':
		high := c.hex4(at)
		if !utf16.IsSurrogate(high) {
			return high
		}
		if high >= 0xdc00 || !c.take('\\') || !c.take('u') {
			c.stop(at, "unpaired surrogate escape")
		}
		low := c.hex4(c.pos - 2)
		if low < 0xdc00 || low > 0xdfff {
			c.stop(at, "unpaired surrogate escape")
		}
		return utf16.DecodeRune(high, low)
	}
	c.stop(at, "invalid escape")
	return 0
}

// Count code points for values. Retain only enough decoded key bytes to
// distinguish keys up to the limit from oversized ones.
func (c *checker) quoted(key bool) int {
	c.pos++
	c.key = c.key[:0]
	chars := 0
	for {
		b := c.peek()
		var r rune
		switch {
		case b == '"':
			c.pos++
			return chars
		case b < ' ':
			c.stop(c.pos, "control character in string")
		case b == '\\':
			r = c.escape()
		case b < utf8.RuneSelf:
			r = rune(b)
			c.pos++
		default:
			var size int
			r, size = utf8.DecodeRune(c.data[c.pos:])
			if size == 1 {
				c.stop(c.pos, "invalid UTF-8")
			}
			c.pos += size
		}
		if key && len(c.key) <= keyLimit {
			c.key = utf8.AppendRune(c.key, r)
		}
		chars++
	}
}

func digit(b byte) bool { return '0' <= b && b <= '9' }

func (c *checker) digits() int {
	if !digit(c.peek()) {
		c.stop(c.pos, "invalid number")
	}
	n := 0
	for c.pos < len(c.data) && digit(c.data[c.pos]) {
		// Once beyond all schema ranges, only the remaining syntax matters.
		if n <= 1048576 {
			n = n*10 + int(c.data[c.pos]-'0')
		}
		c.pos++
	}
	return n
}

func (c *checker) number() (int, bool) {
	negative := c.take('-')
	n := 0
	if !c.take('0') {
		n = c.digits()
	}
	if negative {
		n = -n
	}
	whole := true
	if c.take('.') {
		c.digits()
		whole = false
	}
	if c.take('e') || c.take('E') {
		if !c.take('+') {
			c.take('-')
		}
		c.digits()
		whole = false
	}
	return n, whole
}

func (c *checker) wrong(at int, f *field) {
	c.report(at, f.name+" must be "+f.kind)
}

func (c *checker) value(f *field, depth int) {
	c.space()
	at := c.pos
	b := c.peek()
	switch {
	case b == '{':
		var fields []field
		if f == &document {
			fields = root
		} else if f != nil && f.kind == "an object" {
			fields = limits
		} else if f != nil {
			c.wrong(at, f)
		}
		c.object(fields, depth+1)
	case b == '[':
		c.array(f, depth+1)
	case b == '"':
		n := c.quoted(false)
		if f != nil {
			if f.kind != "a string" {
				c.wrong(at, f)
			} else if n < f.low || n > f.high {
				c.report(at, fmt.Sprintf("%s must have %d to %d characters", f.name, f.low, f.high))
			}
		}
	case b == '-' || digit(b):
		n, whole := c.number()
		if f != nil {
			if f.kind != "an integer" || !whole {
				c.wrong(at, f)
			} else if n < f.low || n > f.high {
				c.report(at, fmt.Sprintf("%s must be between %d and %d", f.name, f.low, f.high))
			}
		}
	case b == 't' || b == 'f' || b == 'n':
		word := "null"
		if b == 't' {
			word = "true"
		} else if b == 'f' {
			word = "false"
		}
		for i := 0; i < len(word); i++ {
			if c.peek() != word[i] {
				c.stop(c.pos, "unexpected character")
			}
			c.pos++
		}
		if f != nil && (f.kind != "true or false" || b == 'n') {
			c.wrong(at, f)
		}
	default:
		c.stop(at, "unexpected character")
	}
}

func (c *checker) enter(depth int) {
	if depth > 16 {
		c.stop(c.pos, "nesting is deeper than 16 levels")
	}
	c.pos++
}

func (c *checker) array(f *field, depth int) {
	at := c.pos
	c.enter(depth)
	var item *field
	if f != nil {
		if f.kind == "a list of strings" {
			item = &tag
		} else {
			c.wrong(at, f)
		}
	}
	c.space()
	if c.take(']') {
		return
	}
	for count := 0; ; count++ {
		c.space()
		if item != nil && count == f.high {
			c.report(c.pos, "tags may have at most 8 items")
		}
		c.value(item, depth)
		c.space()
		if c.take(']') {
			return
		}
		if c.peek() != ',' {
			c.stop(c.pos, "expected ',' or ']'")
		}
		c.pos++
	}
}

func displayKey(raw []byte) string {
	if len(raw) > 40 {
		return ""
	}
	for _, b := range raw {
		if b >= utf8.RuneSelf {
			return ""
		}
	}
	return " " + string(raw)
}

func (c *checker) member(fields []field, seen map[string]bool) *field {
	start := c.pos
	if c.peek() != '"' {
		c.stop(start, "expected a string key")
	}
	c.quoted(true)
	if len(c.key) > keyLimit {
		c.report(start, "key is longer than 256 bytes")
		return nil
	}
	name := string(c.key)
	if seen[name] {
		c.report(start, "duplicate field"+displayKey(c.data[start:c.pos]))
		return nil
	}
	seen[name] = true
	for i := range fields {
		if fields[i].name == name {
			return &fields[i]
		}
	}
	c.report(start, "unknown field"+displayKey(c.data[start:c.pos]))
	return nil
}

func (c *checker) object(fields []field, depth int) {
	c.enter(depth)
	c.space()
	seen := make(map[string]bool)
	if c.peek() != '}' {
		for {
			c.space()
			f := c.member(fields, seen)
			c.space()
			if c.peek() != ':' {
				c.stop(c.pos, "expected ':' after the key")
			}
			c.pos++
			c.value(f, depth)
			c.space()
			if c.peek() == '}' {
				break
			}
			if !c.take(',') {
				c.stop(c.pos, "expected ',' or '}'")
			}
		}
	}
	for _, f := range fields {
		if f.required && !seen[f.name] {
			c.report(c.pos, "missing required field \""+f.name+"\"")
		}
	}
	c.pos++
}

func (c *checker) run() {
	defer func() {
		if reason := recover(); reason != nil && reason != (stopped{}) {
			panic(reason)
		}
	}()
	c.value(&document, 0)
	c.space()
	if c.pos < len(c.data) {
		c.stop(c.pos, "unexpected content after the document")
	}
}

func fail(why string) {
	fmt.Fprintln(os.Stderr, "config_check:", why)
	os.Exit(2)
}

func main() {
	data, err := io.ReadAll(io.LimitReader(os.Stdin, inputLimit+1))
	if err != nil {
		fail("input read failed")
	}
	if len(data) > inputLimit {
		fail("input is larger than 4 MiB")
	}
	c := checker{data: data, line: 1}
	c.run()
	if c.problems > 0 {
		if _, err := c.output.WriteTo(os.Stdout); err != nil {
			fail("output write failed")
		}
		os.Exit(1)
	}
}
