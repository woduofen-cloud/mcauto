package main

import (
	"errors"
	"io"
	"math"
	"os"
	"strconv"
	"strings"
	"time"
)

type processStatus uint8

const (
	processUnknown processStatus = iota
	processDead
	processRunning
)

type runID struct {
	pid     int
	written time.Time
}

// A missing PID differs from an unreadable or partially rewritten one. Never
// infer a crash from the latter.
func readPID(path string) (runID, processStatus) {
	f, err := openRegular(path)
	if errors.Is(err, os.ErrNotExist) {
		return runID{}, processDead
	}
	if err != nil {
		return runID{}, processUnknown
	}
	defer f.Close()
	b, err := io.ReadAll(io.LimitReader(f, 32))
	pid, parseErr := strconv.Atoi(strings.TrimSpace(string(b)))
	if err != nil || parseErr != nil || len(b) == 32 || pid <= 0 || pid > math.MaxInt32 {
		return runID{}, processUnknown
	}
	info, err := f.Stat()
	if err != nil {
		return runID{}, processUnknown
	}
	id := runID{pid: pid, written: info.ModTime()}
	return id, processStatusOf(pid)
}

func openRegular(path string) (*os.File, error) {
	info, err := os.Lstat(path)
	if err != nil {
		return nil, err
	}
	if !info.Mode().IsRegular() {
		return nil, errors.New("不是普通文件")
	}
	return os.Open(path)
}
