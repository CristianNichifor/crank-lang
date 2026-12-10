package main

import (
	"bytes"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"os"
	"runtime"
	"unicode/utf8"
	"unsafe"
)

const (
	allocationLimit = 64 * 1024 * 1024
	maxBuckets      = 1 << 20
	initialBuckets  = 8
	hashModulus     = 1000000007
)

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

// Parser-owned descriptors contain offsets rather than Go pointers. Their
// backing typed slices are carved from the single arena, including empty slabs.
// This keeps the byte slab pointer-free for Go GC while retaining its owner.
type buffer struct{ offset, length, capacity int }
type entry struct{ section, key, value buffer }
type slot struct {
	composite buffer
	index     int
}
type bucket struct{ items buffer }
type hindex struct {
	buckets       buffer
	active, count int
}
type report struct {
	entries, sectionBytes, keyBytes, valueBytes uint64
	digest                                      uint32
}

type arena struct {
	data       []byte
	used, live int
}

func newArena() arena {
	// Go does not specify byte-slice alignment. At most 15 extra host bytes
	// provide a 16-aligned region with exactly allocationLimit usable bytes.
	raw := make([]byte, allocationLimit+15)
	shift := int((-uintptr(unsafe.Pointer(&raw[0]))) & 15)
	return arena{data: raw[shift : shift+allocationLimit]}
}

func (a *arena) allocate(count, width int) (buffer, error) {
	if count < 0 || width <= 0 || count > allocationLimit/width {
		return buffer{}, allocationFailed
	}
	size := count * width
	rounded := (size + 15) &^ 15
	if a.used > allocationLimit-16 || rounded > allocationLimit-a.used-16 {
		return buffer{}, allocationFailed
	}
	header := a.data[a.used : a.used+16]
	binary.LittleEndian.PutUint64(header, 1)
	binary.LittleEndian.PutUint64(header[8:], uint64(size))
	value := buffer{offset: a.used + 16, capacity: count}
	a.used += 16 + rounded
	a.live++
	return value, nil
}

func (a *arena) release(b buffer) {
	if b.offset == 0 {
		return
	}
	header := a.data[b.offset-16 : b.offset]
	if binary.LittleEndian.Uint64(header) != 1 || a.live == 0 {
		panic("invalid arena release")
	}
	binary.LittleEndian.PutUint64(header, 0)
	a.live--
}

func (a *arena) close() {
	if a.live != 0 {
		panic("live arena allocations")
	}
	runtime.KeepAlive(a.data)
	a.data = nil // The Go collector releases the backing object in its own time.
}

func reserve[T any](a *arena, count int) (buffer, error) {
	var item T
	return a.allocate(count, int(unsafe.Sizeof(item)))
}

func slab[T any](a *arena, b buffer) []T {
	if b.capacity == 0 {
		return nil
	}
	// All supported T contain only integer descriptors, never GC pointers.
	// Arena payloads are 16-aligned and allocate() checked the entire extent.
	return unsafe.Slice((*T)(unsafe.Pointer(&a.data[b.offset])), b.capacity)[:b.length]
}

func (a *arena) bytes(b buffer) []byte {
	return a.data[b.offset : b.offset+b.length]
}

func copyField(a *arena, data []byte) (buffer, error) {
	out, err := reserve[byte](a, len(data))
	if err != nil {
		return buffer{}, err
	}
	out.length = len(data)
	copy(a.bytes(out), data)
	return out, nil
}

func decodeValue(a *arena, data []byte, length int) (buffer, error) {
	out, err := reserve[byte](a, length)
	if err != nil {
		return buffer{}, err
	}
	out.length = length
	target := a.bytes(out)
	at := 0
	for cursor := 0; cursor < len(data); cursor++ {
		value := data[cursor]
		if value == '\\' {
			cursor++
			value = unescape(data[cursor])
		}
		target[at] = value
		at++
	}
	return out, nil
}

func grow[T any](a *arena, b *buffer, target int) bool {
	if target <= b.capacity {
		return true
	}
	next, err := reserve[T](a, target)
	if err != nil {
		return false
	}
	next.length = b.length
	copy(slab[T](a, next), slab[T](a, *b))
	a.release(*b)
	*b = next
	return true
}

func appendEntry(a *arena, items *buffer, value entry) bool {
	if items.length == items.capacity {
		needed := items.length + 1
		var item entry
		maxEntries := allocationLimit / int(unsafe.Sizeof(item))
		if needed > maxEntries {
			return false
		}
		target := needed
		if items.capacity >= 2 && items.capacity <= maxEntries/2 {
			target = 2 * items.capacity
		}
		if !grow[entry](a, items, target) && (target == needed || !grow[entry](a, items, needed)) {
			return false
		}
	}
	items.length++
	slab[entry](a, *items)[items.length-1] = value
	return true
}

func growBucket(a *arena, b *bucket) bool {
	needed := b.items.length + 1
	var item slot
	limit := allocationLimit / int(unsafe.Sizeof(item))
	if needed > limit {
		return false
	}
	target := needed
	if b.items.capacity < 4 {
		target = 4
	} else if b.items.capacity <= limit/2 {
		target = 2 * b.items.capacity
	}
	if target < needed {
		target = needed
	}
	return grow[slot](a, &b.items, target) || target != needed && grow[slot](a, &b.items, needed)
}

func hashBytes(h uint64, data []byte) uint64 {
	for _, b := range data {
		h = (h*31 + uint64(b)) % hashModulus
	}
	return h
}

// Reserve all destinations and scratch before moving any complete slot.
func rehash(a *arena, index *hindex) {
	n := index.active
	doubled := 2 * n
	if index.buckets.length < doubled {
		if !grow[bucket](a, &index.buckets, doubled) {
			return
		}
		for index.buckets.length < doubled {
			empty, err := reserve[slot](a, 0)
			if err != nil {
				return
			}
			index.buckets.length++
			slab[bucket](a, index.buckets)[index.buckets.length-1] = bucket{empty}
		}
	}
	buckets := slab[bucket](a, index.buckets)
	longest := 0
	for i := 0; i < n; i++ {
		moving := 0
		for _, item := range slab[slot](a, buckets[i].items) {
			if hashBytes(7, a.bytes(item.composite))%uint64(doubled) >= uint64(n) {
				moving++
			}
		}
		if !grow[slot](a, &buckets[i+n].items, moving) {
			return
		}
		if buckets[i].items.length > longest {
			longest = buckets[i].items.length
		}
	}
	scratch, err := reserve[slot](a, longest)
	if err != nil {
		return
	}
	for i := 0; i < n; i++ {
		source := &buckets[i].items
		for source.length > 0 {
			item := slab[slot](a, *source)[source.length-1]
			source.length--
			scratch.length++
			slab[slot](a, scratch)[scratch.length-1] = item
		}
		for scratch.length > 0 {
			item := slab[slot](a, scratch)[scratch.length-1]
			scratch.length--
			target := hashBytes(7, a.bytes(item.composite)) % uint64(doubled)
			destination := &buckets[target].items
			if destination.length >= destination.capacity {
				panic("rehash capacity")
			}
			destination.length++
			slab[slot](a, *destination)[destination.length-1] = item
		}
	}
	a.release(scratch)
	index.active = doubled
}

func releaseEntry(a *arena, item entry) {
	a.release(item.section)
	a.release(item.key)
	a.release(item.value)
}

func cleanup(a *arena, items buffer, index hindex) {
	for _, item := range slab[entry](a, items) {
		releaseEntry(a, item)
	}
	a.release(items)
	for _, chain := range slab[bucket](a, index.buckets) {
		for _, item := range slab[slot](a, chain.items) {
			a.release(item.composite)
		}
		a.release(chain.items)
	}
	a.release(index.buckets)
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

// Upper bound on Pair lines, as core.config_arena's pair_candidates counts them.
func pairCandidates(data []byte) int {
	count := 0
	atLineStart := true
	for _, b := range data {
		if atLineStart && (nameStart(b) || b == ' ' || b == '\t') {
			count++
		}
		atLineStart = b == '\n' || b == '\r'
	}
	return count
}

// Unified's pre-sized request (half the candidates, 8..2^20), rounded up to a
// power of two as Map.new_in does.
func indexBuckets(pairs int) int {
	needed := min(max(pairs/2+pairs%2, initialBuckets), maxBuckets)
	size := 1
	for size < needed {
		size *= 2
	}
	return size
}

// Map.new_in: on failure every carve made so far is released.
func newIndex(a *arena, size int) (hindex, error) {
	var index hindex
	var err error
	index.buckets, err = reserve[bucket](a, size)
	if err != nil {
		return hindex{}, err
	}
	for index.buckets.length < size {
		empty, e := reserve[slot](a, 0)
		if e != nil {
			cleanup(a, buffer{}, index)
			return hindex{}, e
		}
		index.buckets.length++
		slab[bucket](a, index.buckets)[index.buckets.length-1] = bucket{empty}
	}
	index.active = size
	return index, nil
}

func parse(a *arena, data []byte) (report, diagnostic, error) {
	var items buffer
	var index hindex
	defer func() { cleanup(a, items, index) }()
	if !utf8.Valid(data) {
		return report{}, diagnostic{"invalid-utf8", span{0, len(data)}}, nil
	}
	var err error
	items, err = reserve[entry](a, 0)
	if err != nil {
		return report{}, diagnostic{}, err
	}
	// Pre-sized so parsing does not rehash; falls back to eight buckets.
	index, err = newIndex(a, indexBuckets(pairCandidates(data)))
	if err != nil {
		index, err = newIndex(a, initialBuckets)
		if err != nil {
			return report{}, diagnostic{}, err
		}
	}
	var section span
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
		scanned := scanLine(data, start, end)
		if scanned.diagnostic.kind != "" {
			return report{}, scanned.diagnostic, nil
		}
		if scanned.ignored {
			continue
		}
		pair := scanned.assignment
		if scanned.header {
			section = pair.name
			continue
		}
		sectionBytes := data[section.start:section.end]
		key := data[pair.name.start:pair.name.end]
		temp, e := reserve[byte](a, len(sectionBytes)+1+len(key))
		if e != nil {
			return report{}, diagnostic{}, e
		}
		temp.length = temp.capacity
		offered := a.bytes(temp)
		copy(offered, sectionBytes)
		offered[len(sectionBytes)] = 0
		copy(offered[len(sectionBytes)+1:], key)
		// Validate offered composite before lookup, as Map.add does.
		if !utf8.Valid(offered) {
			panic("invalid offered composite")
		}
		hash := hashBytes(7, offered)
		chain := &slab[bucket](a, index.buckets)[hash%uint64(index.active)]
		for _, prior := range slab[slot](a, chain.items) {
			if bytes.Equal(a.bytes(prior.composite), offered) {
				a.release(temp)
				return report{}, diagnostic{"duplicate-key", pair.name}, nil
			}
		}
		if index.count >= 2*index.active && index.active < maxBuckets {
			rehash(a, &index)
		}
		// Recompute after optional rehash, preserving the reference work.
		chain = &slab[bucket](a, index.buckets)[hashBytes(7, offered)%uint64(index.active)]
		stored, e := reserve[byte](a, temp.length)
		if e != nil {
			a.release(temp)
			return report{}, diagnostic{}, e
		}
		stored.length = temp.length
		if chain.items.length == chain.items.capacity && !growBucket(a, chain) {
			a.release(temp)
			a.release(stored)
			return report{}, diagnostic{}, allocationFailed
		}
		copy(a.bytes(stored), offered)
		if !utf8.Valid(a.bytes(stored)) {
			panic("invalid stored Text")
		}
		chain.items.length++
		slab[slot](a, chain.items)[chain.items.length-1] = slot{stored, items.length}
		index.count++
		a.release(temp)
		var item entry
		item.section, e = copyField(a, sectionBytes)
		if e == nil {
			item.key, e = copyField(a, key)
		}
		if e == nil {
			item.value, e = decodeValue(a, data[pair.contents.start:pair.contents.end], pair.decodedLength)
		}
		if e != nil || !appendEntry(a, &items, item) {
			releaseEntry(a, item)
			return report{}, diagnostic{}, allocationFailed
		}
	}
	return summarize(a, items), diagnostic{}, nil
}

func fold(seed uint32, data []byte) uint32 {
	for _, value := range data {
		seed = (seed*257 + uint32(value)) % 65521
	}
	return seed * 257 % 65521
}

func summarize(a *arena, items buffer) report {
	out := report{entries: uint64(items.length), digest: 1}
	for _, item := range slab[entry](a, items) {
		out.sectionBytes += uint64(item.section.length)
		out.keyBytes += uint64(item.key.length)
		out.valueBytes += uint64(item.value.length)
		out.digest = fold(fold(fold(out.digest, a.bytes(item.section)), a.bytes(item.key)), a.bytes(item.value))
	}
	return out
}

func run(input io.Reader) (report, diagnostic, error) {
	data, err := readInput(input)
	if err != nil {
		return report{}, diagnostic{}, err
	}
	a := newArena() // After input, before parsing even empty or invalid input.
	defer a.close()
	return parse(&a, data)
}

func main() {
	result, problem, err := run(os.Stdin)
	status := 0
	var outputErr error
	if err != nil {
		_, outputErr = fmt.Fprintln(os.Stdout, err)
		status = 1
	} else if problem.kind != "" {
		_, outputErr = fmt.Fprintf(os.Stdout, "error %s bytes %d %d\n", problem.kind, problem.start, problem.end)
		status = 1
	} else {
		_, outputErr = fmt.Fprintf(os.Stdout, "entries %d section-bytes %d key-bytes %d value-bytes %d digest %d\n",
			result.entries, result.sectionBytes, result.keyBytes, result.valueBytes, result.digest)
	}
	if outputErr != nil {
		fmt.Fprintln(os.Stdout, "output write failed")
		status = 1
	}
	if status != 0 {
		os.Exit(status)
	}
}
