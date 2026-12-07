package main

import (
	"bufio"
	"bytes"
	"io"
	"os"
	"strings"
)

// Keep offsets at complete lines, and never replay the tail that predates monitoring.
// If a writer replaces/truncates the log, start at the new file instead.
type logCursor struct {
	file           os.FileInfo
	offset         int64
	discardPartial bool
}

const scanLogBytes = 128 << 10

func (c *logCursor) read(path string, baseline bool, line func(string)) (gap bool) {
	f, err := openRegular(path)
	if err != nil {
		return false
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return false
	}
	if c.file == nil || !os.SameFile(c.file, info) || info.Size() < c.offset {
		c.offset, c.discardPartial = 0, false
	}
	c.file = info
	if baseline {
		c.offset = info.Size()
		c.discardPartial = false
		if c.offset > 0 {
			var last [1]byte
			if _, err := f.ReadAt(last[:], c.offset-1); err == nil {
				c.discardPartial = last[0] != '\n'
			}
		}
		return false
	}
	if size := info.Size(); size-c.offset > scanLogBytes {
		c.offset, c.discardPartial = size-scanLogBytes, true
		gap = true
	}
	if _, err := f.Seek(c.offset, io.SeekStart); err != nil {
		return gap
	}
	r := bufio.NewReaderSize(io.LimitReader(f, info.Size()-c.offset), 16<<10)
	for {
		chunk, err := r.ReadSlice('\n')
		if err == bufio.ErrBufferFull {
			c.offset += int64(len(chunk))
			c.discardPartial = true
			continue
		}
		if err != nil {
			return gap
		}
		c.offset += int64(len(chunk))
		if c.discardPartial {
			c.discardPartial = false
			continue
		}
		line(strings.TrimSpace(string(bytes.TrimSuffix(chunk, []byte{'\n'}))))
	}
}
