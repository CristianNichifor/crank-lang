// Go port of applications/kv. Only keys and record offsets remain in the
// index. Values live in the file or in the pending append buffer.
package main

import (
	"bufio"
	"bytes"
	"encoding/binary"
	"errors"
	"fmt"
	"hash/crc32"
	"io"
	"os"
	"path"
	"runtime"
	"sort"
	"strings"
	"syscall"
	"unicode/utf8"
)

const (
	magic     = "crank-kv 1\n"
	header    = 16
	maxKey    = 255
	maxValue  = 1 << 20
	maxStore  = 64 << 20
	deleted   = 1 << 31
	window    = 1179648
	threshold = 65536
)

var (
	usage       = errors.New("usage: kv FILE get KEY | set KEY VALUE | delete KEY | list | compact | batch")
	badLine     = errors.New("a line is: get KEY, set KEY VALUE or delete KEY")
	badKey      = errors.New("a key is 1 to 255 bytes of UTF-8 without spaces and control characters")
	missing     = errors.New("no such key")
	readFailed  = errors.New("input read failed")
	writeFailed = errors.New("file write failed")
	syncFailed  = errors.New("file sync failed")
	damaged     = errors.New("the store is damaged; nothing was changed")
)

type command struct {
	verb  string
	key   []byte
	value []byte
}

func (cmd command) check() error {
	if len(cmd.key) == 0 || len(cmd.key) > maxKey || !utf8.Valid(cmd.key) {
		return badKey
	}
	for _, b := range cmd.key {
		if b <= ' ' || b == 127 {
			return badKey
		}
	}
	if len(cmd.value) > maxValue {
		return errors.New("a value is at most 1048576 bytes")
	}
	return nil
}

func arguments(args []string) (command, error) {
	if len(args) == 0 {
		return command{}, usage
	}
	cmd := command{verb: args[0]}
	switch {
	case len(args) == 1 && (cmd.verb == "list" || cmd.verb == "compact" || cmd.verb == "batch"):
		return cmd, nil
	case len(args) == 2 && (cmd.verb == "get" || cmd.verb == "delete"):
		cmd.key = []byte(args[1])
	case len(args) == 3 && cmd.verb == "set":
		cmd.key, cmd.value = []byte(args[1]), []byte(args[2])
	default:
		return cmd, usage
	}
	return cmd, cmd.check()
}

func parse(line []byte) (command, error) {
	verb, rest, ok := bytes.Cut(line, []byte(" "))
	if !ok {
		return command{}, badLine
	}
	cmd := command{verb: string(verb), key: rest}
	switch cmd.verb {
	case "get", "delete":
	case "set":
		cmd.key, cmd.value, ok = bytes.Cut(rest, []byte(" "))
		if !ok {
			return command{}, badLine
		}
	default:
		return command{}, badLine
	}
	return cmd, cmd.check()
}

type place struct {
	at     int64
	length int
}

type store struct {
	file       *os.File
	index      map[string]place
	whole      int64
	unfinished bool
	held       []byte
	output     []byte
}

// A zero-filled suffix is an unfinished write. A damaged record elsewhere
// must reject the entire store before the writer changes anything.
func zeroTail(r *bufio.Reader) error {
	for {
		data, err := r.Peek(window)
		for _, b := range data {
			if b != 0 {
				return damaged
			}
		}
		if err == io.EOF {
			return nil
		}
		if err != nil {
			return readFailed
		}
		r.Discard(len(data))
	}
}

func (s *store) scan() error {
	r := bufio.NewReaderSize(s.file, window)
	data, err := r.Peek(len(magic))
	if err != nil && err != io.EOF {
		return readFailed
	}
	if string(data) != magic {
		return errors.New("this file is not a store")
	}
	r.Discard(len(magic))
	s.whole = int64(len(magic))
	s.index = make(map[string]place, 64)
	for {
		head, err := r.Peek(header)
		if err == io.EOF {
			s.unfinished = len(head) > 0
			return nil
		}
		if err != nil {
			return readFailed
		}
		first := binary.LittleEndian.Uint32(head[4:])
		key := int(first &^ deleted)
		value := binary.LittleEndian.Uint32(head[8:])
		sum := binary.LittleEndian.Uint32(head[12:])
		if crc32.ChecksumIEEE(head[4:]) != binary.LittleEndian.Uint32(head) ||
			key == 0 || key > maxKey || value > maxValue {
			s.unfinished = true
			return zeroTail(r)
		}
		size := header + key + int(value)
		record, err := r.Peek(size)
		if err == io.EOF {
			s.unfinished = true
			return nil
		}
		if err != nil {
			return readFailed
		}
		if crc32.ChecksumIEEE(record[header:]) != sum {
			return damaged
		}
		name := record[header : header+key]
		if first&deleted != 0 {
			delete(s.index, string(name))
		} else {
			s.index[string(name)] = place{s.whole, int(value)}
		}
		r.Discard(size)
		s.whole += int64(size)
	}
}

func (s *store) flush(end *os.File) error {
	if len(s.held) == 0 {
		return nil
	}
	if _, err := end.Write(s.held); err != nil {
		return writeFailed
	}
	s.whole += int64(len(s.held))
	s.held = s.held[:0]
	return nil
}

func (s *store) finish(end *os.File) error {
	if err := s.flush(end); err != nil {
		return err
	}
	if end.Sync() != nil {
		return syncFailed
	}
	return s.print()
}

func (s *store) print() error {
	if len(s.output) > 0 {
		if _, err := os.Stdout.Write(s.output); err != nil {
			return writeFailed
		}
		s.output = s.output[:0]
	}
	return nil
}

func (s *store) get(key []byte) error {
	p, ok := s.index[string(key)]
	if !ok {
		return missing
	}
	at := p.at + int64(header+len(key))
	if p.at >= s.whole {
		start := at - s.whole
		s.output = append(s.output, s.held[start:start+int64(p.length)]...)
	} else if p.length > 0 {
		start := len(s.output)
		s.output = append(s.output, make([]byte, p.length)...)
		if _, err := s.file.ReadAt(s.output[start:], at); err != nil {
			s.output = s.output[:start]
			return readFailed
		}
	}
	s.output = append(s.output, '\n')
	return nil
}

func (s *store) apply(cmd command, end *os.File) error {
	if cmd.verb == "get" {
		return s.get(cmd.key)
	}
	first := uint32(len(cmd.key))
	if cmd.verb == "delete" {
		if _, ok := s.index[string(cmd.key)]; !ok {
			return missing
		}
		first |= deleted
	}
	start := len(s.held)
	at := s.whole + int64(start)
	if at+int64(header+len(cmd.key)+len(cmd.value)) > maxStore {
		return errors.New("a store has at most 64 MiB; compact it or delete some keys")
	}
	s.held = append(s.held, make([]byte, header)...)
	s.held = append(s.held, cmd.key...)
	s.held = append(s.held, cmd.value...)
	record := s.held[start:]
	binary.LittleEndian.PutUint32(record[4:], first)
	binary.LittleEndian.PutUint32(record[8:], uint32(len(cmd.value)))
	binary.LittleEndian.PutUint32(record[12:], crc32.ChecksumIEEE(record[header:]))
	binary.LittleEndian.PutUint32(record, crc32.ChecksumIEEE(record[4:header]))
	if cmd.verb == "delete" {
		delete(s.index, string(cmd.key))
	} else {
		s.index[string(cmd.key)] = place{at, len(cmd.value)}
	}
	if len(s.held) >= threshold {
		return s.flush(end)
	}
	return nil
}

// A missing key marks the batch but does not stop it. A bad line commits
// the earlier lines and their output before reporting the failure.
func (s *store) batch(input []byte, end *os.File) (bool, error) {
	absent := false
	for number := 1; len(input) > 0; number++ {
		line, rest, _ := bytes.Cut(input, []byte("\n"))
		input = rest
		cmd, err := parse(line)
		if err == nil {
			err = s.apply(cmd, end)
		}
		switch err {
		case nil:
		case missing:
			absent = true
			fmt.Fprintf(os.Stderr, "kv: line %d: %s\n", number, err)
		case writeFailed:
			// A partial record may be on disk. Do not retry the write.
			return false, err
		default:
			if later := s.finish(end); later != nil {
				return false, later
			}
			fmt.Fprintf(os.Stderr, "kv: line %d: %s\n", number, err)
			return false, errors.New("the batch stopped there; what came before that line is kept")
		}
		if len(s.output) >= threshold {
			if err := s.print(); err != nil {
				return false, err
			}
		}
	}
	return absent, s.finish(end)
}

func (s *store) keys() []string {
	keys := make([]string, 0, len(s.index))
	for k := range s.index {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	return keys
}

func (s *store) list() error {
	for _, key := range s.keys() {
		s.output = append(s.output, key...)
		s.output = append(s.output, '\n')
		if len(s.output) >= threshold {
			if err := s.print(); err != nil {
				return err
			}
		}
	}
	return s.print()
}

func (s *store) image() ([]byte, error) {
	if s.unfinished {
		data := make([]byte, s.whole)
		if _, err := s.file.ReadAt(data, 0); err != nil {
			return nil, readFailed
		}
		return data, nil
	}
	size := len(magic)
	for key, p := range s.index {
		size += header + len(key) + p.length
	}
	data := make([]byte, size)
	at := copy(data, magic)
	for _, key := range s.keys() {
		p := s.index[key]
		next := at + header + len(key) + p.length
		if _, err := s.file.ReadAt(data[at:next], p.at); err != nil {
			return nil, readFailed
		}
		at = next
	}
	return data, nil
}

func cause(err error, fallback string) error {
	switch {
	case errors.Is(err, os.ErrNotExist):
		return errors.New("no such file or directory")
	case errors.Is(err, os.ErrPermission), errors.Is(err, syscall.EROFS):
		return errors.New("permission denied")
	case errors.Is(err, os.ErrExist):
		return errors.New("file already exists")
	case errors.Is(err, syscall.EISDIR):
		return errors.New("path is a directory")
	case errors.Is(err, syscall.ENOTDIR):
		return errors.New("path is not a directory")
	case errors.Is(err, syscall.ELOOP):
		return errors.New("path crosses a symbolic link")
	}
	return errors.New(fallback)
}

func checkPath(root *os.Root, name string) error {
	if strings.HasPrefix(name, "/") {
		return errors.New("path escapes directory")
	}
	if !utf8.ValidString(name) {
		return errors.New("invalid path segment")
	}
	for _, part := range strings.Split(name, "/") {
		if part == ".." {
			return errors.New("path escapes directory")
		}
		if part == "" || part == "." {
			return errors.New("invalid path segment")
		}
		for _, c := range part {
			if c < ' ' || c == 127 || c == '\\' || c == ':' {
				return errors.New("invalid path segment")
			}
		}
	}
	for prefix := name; prefix != "."; prefix = path.Dir(prefix) {
		info, err := root.Lstat(prefix)
		if err == nil && info.Mode()&os.ModeSymlink != 0 {
			return errors.New("path crosses a symbolic link")
		}
	}
	return nil
}

// Publish a synced file in the same directory while holding the writer lock.
func replace(root *os.Root, name string, data []byte) error {
	old, err := root.Lstat(name)
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		return cause(err, "file open failed")
	}
	dir := path.Dir(name)
	var spare string
	var file *os.File
	for i := 0; ; i++ {
		spare = path.Join(dir, fmt.Sprintf(".crank-%08x.tmp", i))
		file, err = root.OpenFile(spare, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0666)
		if !errors.Is(err, os.ErrExist) {
			break
		}
	}
	if err != nil {
		return cause(err, "file open failed")
	}
	published := false
	defer func() {
		if !published {
			root.Remove(spare)
		}
	}()
	if old != nil {
		if err := file.Chmod(old.Mode()); err != nil {
			file.Close()
			return cause(err, "file open failed")
		}
	}
	if _, err := file.Write(data); err != nil {
		file.Close()
		return writeFailed
	}
	if file.Sync() != nil {
		file.Close()
		return syncFailed
	}
	if file.Close() != nil {
		return errors.New("file close failed")
	}
	if err := root.Rename(spare, name); err != nil {
		return cause(err, "rename failed")
	}
	published = true
	if runtime.GOOS != "windows" {
		if folder, err := root.Open(dir); err == nil {
			defer folder.Close()
			if folder.Sync() != nil {
				return syncFailed
			}
		}
	}
	return nil
}

func (s *store) execute(root *os.Root, name string, cmd command) (bool, error) {
	switch cmd.verb {
	case "get":
		if err := s.get(cmd.key); err != nil {
			return false, err
		}
		return false, s.print()
	case "list":
		return false, s.list()
	case "delete":
		if _, ok := s.index[string(cmd.key)]; !ok {
			return false, missing
		}
	}
	var input []byte
	if cmd.verb == "batch" {
		var err error
		input, err = io.ReadAll(os.Stdin)
		if err != nil {
			return false, readFailed
		}
	}
	end, err := root.OpenFile(name, os.O_WRONLY|os.O_CREATE|os.O_APPEND, 0666)
	if err != nil {
		return false, cause(err, "file open failed")
	}
	defer end.Close()
	if cmd.verb == "batch" {
		return s.batch(input, end)
	}
	if err := s.apply(cmd, end); err != nil {
		return false, err
	}
	return false, s.finish(end)
}

func run(args []string) (bool, error) {
	if len(args) < 2 {
		return false, usage
	}
	name := args[0]
	cmd, err := arguments(args[1:])
	if err != nil {
		return false, err
	}
	root, err := os.OpenRoot(".")
	if err != nil {
		return false, cause(err, "file open failed")
	}
	defer root.Close()
	if err := checkPath(root, name); err != nil {
		return false, err
	}
	writing := cmd.verb != "get" && cmd.verb != "list"
	if writing {
		lock := name + ".lock"
		marker, err := root.OpenFile(lock, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0666)
		if errors.Is(err, os.ErrExist) {
			return false, errors.New("another kv is writing to this store, or one was stopped; delete the .lock file if none is running")
		}
		if err != nil {
			return false, cause(err, "file open failed")
		}
		marker.Close()
		defer root.Remove(lock)
	}

	// Reopen after creation or recovery without releasing the lock.
	for {
		file, err := root.Open(name)
		if err != nil {
			if errors.Is(err, os.ErrNotExist) && (cmd.verb == "set" || cmd.verb == "batch") {
				if err := replace(root, name, []byte(magic)); err != nil {
					return false, err
				}
				continue
			}
			return false, cause(err, "file open failed")
		}
		s := store{file: file}
		if err := s.scan(); err != nil {
			file.Close()
			return false, err
		}
		if !writing || (!s.unfinished && cmd.verb != "compact") {
			defer file.Close()
			return s.execute(root, name, cmd)
		}
		data, err := s.image()
		closeErr := file.Close()
		if err != nil {
			return false, err
		}
		if closeErr != nil {
			return false, errors.New("file close failed")
		}
		if err := replace(root, name, data); err != nil {
			return false, err
		}
		if !s.unfinished {
			return false, nil
		}
		fmt.Fprintln(os.Stderr, "kv: dropped an unfinished write at the end of the store")
	}
}

func main() {
	absent, err := run(os.Args[1:])
	if err != nil {
		fmt.Fprintln(os.Stderr, "kv:", err)
		if err != missing {
			os.Exit(2)
		}
		absent = true
	}
	if absent {
		os.Exit(1)
	}
}
