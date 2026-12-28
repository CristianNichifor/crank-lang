// Go port of applications/log_summary. Only service names survive the input buffer.
package main

import (
	"bufio"
	"fmt"
	"io"
	"os"
	"sort"
)

const chunk = 65536

type service struct {
	name                 string
	count, errors, total uint64
	longest              uint32
}

type malformed struct {
	line uint64
	why  string
}

type summary struct {
	byName map[string]*service
	rows   []*service
	bad    uint64
	first  [5]malformed
}

func blank(c byte) bool { return c == ' ' || c == '\t' || c == '\r' }

func skip(line []byte) []byte {
	for len(line) > 0 && blank(line[0]) {
		line = line[1:]
	}
	return line
}

func field(line []byte) ([]byte, []byte) {
	i := 0
	for i < len(line) && !blank(line[i]) {
		i++
	}
	return line[:i], skip(line[i:])
}

func timestamp(token []byte) bool {
	const shape = "0000-00-00T00:00:00Z"
	if len(token) != len(shape) {
		return false
	}
	for i, c := range token {
		if shape[i] == '0' {
			if c < '0' || c > '9' {
				return false
			}
		} else if c != shape[i] {
			return false
		}
	}
	return true
}

func duration(token []byte) (uint32, string) {
	if len(token) == 0 {
		return 0, "duration is missing"
	}
	negative := token[0] == '-'
	if negative || token[0] == '+' {
		token = token[1:]
	}
	if len(token) == 0 {
		return 0, "duration: bad character"
	}
	const limit = 1<<32 - 1
	var value uint64
	for _, c := range token {
		if c < '0' || c > '9' {
			return 0, "duration: bad character"
		}
		// Continue checking digits after overflow to preserve diagnostic order.
		if value <= limit {
			value = value*10 + uint64(c-'0')
		}
	}
	if value > limit || (negative && value != 0) {
		return 0, "duration: value out of range"
	}
	return uint32(value), ""
}

func (s *summary) add(line []byte) string {
	line = skip(line)
	if len(line) == 0 {
		return ""
	}
	when, line := field(line)
	if !timestamp(when) {
		return "time is not YYYY-MM-DDTHH:MM:SSZ"
	}
	level, line := field(line)
	switch string(level) {
	case "DEBUG", "INFO", "WARN", "ERROR":
	default:
		return "level is not DEBUG, INFO, WARN or ERROR"
	}
	name, line := field(line)
	const badName = "service is not 1 to 64 printable characters"
	if len(name) == 0 || len(name) > 64 {
		return badName
	}
	for _, c := range name {
		if c < '!' || c > '~' {
			return badName
		}
	}
	token, message := field(line)
	millis, why := duration(token)
	if why != "" {
		return why
	}
	if len(message) == 0 {
		return "message is missing"
	}
	row := s.byName[string(name)]
	if row == nil {
		row = &service{name: string(name)}
		s.byName[row.name] = row
		s.rows = append(s.rows, row)
	}
	row.count++
	if string(level) == "ERROR" {
		row.errors++
	}
	row.total += uint64(millis)
	row.longest = max(row.longest, millis)
	return ""
}

func (s *summary) read(input io.Reader) {
	reader := bufio.NewReaderSize(input, chunk)
	for number := uint64(1); ; number++ {
		line, err := reader.ReadSlice('\n')
		// Drain all fragments of an overlong line, counting it once even at EOF.
		long := err == bufio.ErrBufferFull
		for err == bufio.ErrBufferFull {
			line, err = reader.ReadSlice('\n')
		}
		if err != nil && err != io.EOF {
			fail("input read failed")
		}
		if err == nil {
			line = line[:len(line)-1]
		}
		why := "line too long"
		if !long {
			why = s.add(line)
		}
		if why != "" {
			if s.bad < uint64(len(s.first)) {
				s.first[s.bad] = malformed{number, why}
			}
			s.bad++
		}
		if err == io.EOF {
			return
		}
	}
}

func (s *summary) report() {
	sort.SliceStable(s.rows, func(i, j int) bool { return s.rows[i].count > s.rows[j].count })
	width := len("service")
	for _, row := range s.rows {
		width = max(width, len(row.name))
	}
	out := bufio.NewWriter(os.Stdout)
	fmt.Fprintf(out, "%-*s%10s%10s%14s%12s\n", width, "service", "count", "errors", "mean ms", "max ms")
	for _, row := range s.rows {
		mean := (row.total*10 + row.count/2) / row.count
		fmt.Fprintf(out, "%-*s%10d%10d%12d.%d%12d\n", width, row.name, row.count, row.errors, mean/10, mean%10, row.longest)
	}
	fmt.Fprintf(out, "malformed lines: %d\n", s.bad)
	for i := uint64(0); i < s.bad && i < uint64(len(s.first)); i++ {
		fmt.Fprintf(out, "  line %d: %s\n", s.first[i].line, s.first[i].why)
	}
	if out.Flush() != nil {
		fail("output write failed")
	}
}

func fail(why string) {
	fmt.Fprintln(os.Stderr, "log_summary:", why)
	os.Exit(1)
}

func main() {
	if len(os.Args) > 2 {
		fail("usage: log_summary [FILE]")
	}
	input := os.Stdin
	if len(os.Args) == 2 && os.Args[1] != "" {
		file, err := os.Open(os.Args[1])
		if err != nil {
			fail(err.Error())
		}
		defer file.Close()
		input = file
	}
	s := summary{byName: make(map[string]*service)}
	s.read(input)
	s.report()
}
