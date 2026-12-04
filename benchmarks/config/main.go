package main

import (
	"errors"
	"fmt"
	"io"
	"os"
	"strings"
	"unicode/utf8"
	"unsafe"
)

const allocationLimit = 64 * 1024 * 1024

var (
	inputFailed      = errors.New("input read failed")
	allocationFailed = errors.New("allocation failed")
)

type span struct{ start, end int }

type diagnostic struct {
	kind string
	span
}

type assignment struct {
	name, contents span
	decodedLength  int
}

type line struct {
	ignored    bool
	header     bool
	assignment assignment
	diagnostic diagnostic
}

// Each string owns its bytes independently of the source input.
type entry struct{ section, key, value string }

type report struct {
	entries, sectionBytes, keyBytes, valueBytes uint64
	digest                                      uint32
}

func readInput(input io.Reader) ([]byte, error) {
	var data []byte
	used := 0
	for {
		capacity := 4096
		if len(data) != 0 {
			capacity = 2 * len(data)
		}
		if capacity > allocationLimit {
			var extra [1]byte
			_, err := io.ReadFull(input, extra[:])
			if err == io.EOF {
				return data, nil
			}
			if err != nil {
				return nil, inputFailed
			}
			return nil, allocationFailed
		}
		next := make([]byte, capacity)
		copy(next, data[:used])
		data = next
		count, err := io.ReadFull(input, data[used:])
		used += count
		if err == io.EOF || err == io.ErrUnexpectedEOF {
			return data[:used], nil
		}
		if err != nil {
			return nil, inputFailed
		}
	}
}

func syntax(at, end int) diagnostic {
	return diagnostic{"syntax", span{at, min(at+1, end)}}
}

func skipSpace(data []byte, at, end int) int {
	for at < end && (data[at] == ' ' || data[at] == '\t') {
		at++
	}
	return at
}

func nameStart(b byte) bool {
	return b >= 'A' && b <= 'Z' || b >= 'a' && b <= 'z' || b == '_'
}

func nameByte(b byte) bool {
	return nameStart(b) || b >= '0' && b <= '9' || b == '-'
}

// A zero result marks an invalid escape. No supported escape decodes to zero.
func unescape(b byte) byte {
	switch b {
	case '"', '\\':
		return b
	case 'n':
		return '\n'
	case 'r':
		return '\r'
	case 't':
		return '\t'
	}
	return 0
}

func scanValue(data []byte, name span, start, end int) line {
	length := 0
	for cursor := start; cursor < end; cursor++ {
		b := data[cursor]
		switch {
		case b == '"':
			if trailing := skipSpace(data, cursor+1, end); trailing < end {
				return line{diagnostic: syntax(trailing, end)}
			}
			return line{assignment: assignment{name, span{start, cursor}, length}}
		case b == '\\':
			escape := cursor
			cursor++
			if cursor == end || unescape(data[cursor]) == 0 {
				return line{diagnostic: diagnostic{"invalid-escape", span{escape, min(cursor+1, end)}}}
			}
		case b < 32 || b == 127:
			return line{diagnostic: syntax(cursor, end)}
		}
		length++
	}
	return line{diagnostic: syntax(end, end)}
}

func scanLine(data []byte, start, end int) line {
	first := skipSpace(data, start, end)
	if first == end || data[first] == '#' {
		return line{ignored: true}
	}
	header := data[first] == '['
	nameAt := first
	if header {
		nameAt = skipSpace(data, first+1, end)
	}
	if nameAt == end || !nameStart(data[nameAt]) {
		return line{diagnostic: syntax(nameAt, end)}
	}
	after := nameAt + 1
	for after < end && nameByte(data[after]) {
		after++
	}
	name := span{nameAt, after}
	separator := skipSpace(data, after, end)
	if header {
		if separator == end || data[separator] != ']' {
			return line{diagnostic: syntax(separator, end)}
		}
		if trailing := skipSpace(data, separator+1, end); trailing < end {
			return line{diagnostic: syntax(trailing, end)}
		}
		return line{header: true, assignment: assignment{name: name}}
	}
	if separator == end || data[separator] != '=' {
		return line{diagnostic: syntax(separator, end)}
	}
	quote := skipSpace(data, separator+1, end)
	if quote == end || data[quote] != '"' {
		return line{diagnostic: syntax(quote, end)}
	}
	return scanValue(data, name, quote+1, end)
}

func decodeValue(data []byte, length int) string {
	var output strings.Builder
	output.Grow(length)
	run := 0
	for cursor := 0; cursor < len(data); {
		if data[cursor] != '\\' {
			cursor++
			continue
		}
		output.Write(data[run:cursor])
		output.WriteByte(unescape(data[cursor+1]))
		cursor += 2
		run = cursor
	}
	output.Write(data[run:])
	return output.String()
}

func appendEntry(entries []entry, value entry) ([]entry, error) {
	if len(entries) == cap(entries) {
		needed := len(entries) + 1
		const maxEntries = allocationLimit / int(unsafe.Sizeof(entry{}))
		if needed > maxEntries {
			return nil, allocationFailed
		}
		capacity := needed
		if cap(entries) >= 2 && cap(entries) <= maxEntries/2 {
			capacity = 2 * cap(entries)
		}
		next := make([]entry, len(entries), capacity)
		copy(next, entries)
		entries = next
	}
	return append(entries, value), nil
}

func parse(data []byte) (report, diagnostic, error) {
	if !utf8.Valid(data) {
		return report{}, diagnostic{"invalid-utf8", span{0, len(data)}}, nil
	}
	var entries []entry
	var section []byte
	for offset := 0; offset < len(data); {
		start := offset
		for offset < len(data) && data[offset] != '\n' && data[offset] != '\r' {
			offset++
		}
		end := offset
		if offset < len(data) {
			if data[offset] == '\r' {
				if len(data)-offset < 2 || data[offset+1] != '\n' {
					return report{}, syntax(offset, len(data)), nil
				}
				offset++
			}
			offset++
		}
		line := scanLine(data, start, end)
		if line.diagnostic.kind != "" {
			return report{}, line.diagnostic, nil
		}
		if line.ignored {
			continue
		}
		pair := line.assignment
		key := data[pair.name.start:pair.name.end]
		if line.header {
			section = key
			continue
		}
		for _, prior := range entries {
			if prior.section == string(section) && prior.key == string(key) {
				return report{}, diagnostic{"duplicate-key", pair.name}, nil
			}
		}
		value := decodeValue(data[pair.contents.start:pair.contents.end], pair.decodedLength)
		next, err := appendEntry(entries, entry{string(section), string(key), value})
		if err != nil {
			return report{}, diagnostic{}, err
		}
		entries = next
	}
	return summarize(entries), diagnostic{}, nil
}

func fold(seed uint32, value string) uint32 {
	for i := 0; i < len(value); i++ {
		seed = (seed*257 + uint32(value[i])) % 65521
	}
	return seed * 257 % 65521
}

func summarize(entries []entry) report {
	summary := report{entries: uint64(len(entries)), digest: 1}
	for _, row := range entries {
		summary.sectionBytes += uint64(len(row.section))
		summary.keyBytes += uint64(len(row.key))
		summary.valueBytes += uint64(len(row.value))
		summary.digest = fold(fold(fold(summary.digest, row.section), row.key), row.value)
	}
	return summary
}

func run(input io.Reader) (report, diagnostic, error) {
	data, err := readInput(input)
	if err != nil {
		return report{}, diagnostic{}, err
	}
	return parse(data)
}

func main() {
	result, problem, err := run(os.Stdin)
	if err != nil {
		fmt.Fprintln(os.Stdout, err)
		os.Exit(1)
	}
	if problem.kind != "" {
		fmt.Fprintf(os.Stdout, "error %s bytes %d %d\n", problem.kind, problem.start, problem.end)
		os.Exit(1)
	}
	fmt.Fprintf(os.Stdout, "entries %d section-bytes %d key-bytes %d value-bytes %d digest %d\n",
		result.entries, result.sectionBytes, result.keyBytes, result.valueBytes, result.digest)
}
