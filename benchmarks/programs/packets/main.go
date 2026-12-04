package main

import (
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"os"
)

const inputLimit = 64 * 1024 * 1024

type report struct {
	frames, payloadBytes int
	byTag                [3]int
	digest               uint32
}

func summarize(data []byte) (report, error) {
	r := report{digest: 1}
	for offset := 0; offset < len(data); {
		remaining := len(data) - offset
		if remaining < 3 {
			return report{}, errors.New("truncated frame")
		}
		tag := data[offset]
		if tag < 1 || tag > 3 {
			return report{}, errors.New("invalid tag")
		}
		length := int(binary.LittleEndian.Uint16(data[offset+1 : offset+3]))
		if remaining < length+4 {
			return report{}, errors.New("truncated frame")
		}

		trailer := offset + 3 + length
		var sum uint32
		for _, b := range data[offset:trailer] {
			sum += uint32(b)
			r.digest = (r.digest*257 + uint32(b)) % 65521
		}
		checksum := uint32(data[trailer])
		if sum%256 != checksum {
			return report{}, errors.New("checksum mismatch")
		}
		r.digest = (r.digest*257 + checksum) % 65521
		r.frames++
		r.payloadBytes += length
		r.byTag[tag-1]++
		offset = trailer + 1
	}
	return r, nil
}

func run() (report, error) {
	data, err := io.ReadAll(io.LimitReader(os.Stdin, inputLimit+1))
	if err != nil {
		return report{}, errors.New("input read failed")
	}
	if len(data) > inputLimit {
		return report{}, errors.New("allocation failed")
	}
	return summarize(data)
}

func main() {
	r, err := run()
	if err != nil {
		fmt.Println(err)
		os.Exit(1)
	}
	fmt.Printf("frames %d bytes %d tags %d %d %d digest %d\n", r.frames, r.payloadBytes,
		r.byTag[0], r.byTag[1], r.byTag[2], r.digest)
}
