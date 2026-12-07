package main

import (
	"bytes"
	"context"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"time"
)

func inspectInstance(ctx context.Context, dir string, meta instanceMeta, state instanceState) observation {
	path := filepath.Join(dir, "mcauto.pid")
	id, status := readPID(path)
	obs := observation{run: id, status: status}
	if status == processUnknown || (status == processDead && !state.wasRunning) {
		return obs
	}
	if id.pid == 0 {
		id = state.run
	}
	obs.stopping = hasStopMarker(dir, id)
	if status == processRunning && !obs.stopping {
		obs.tps, obs.tpsKnown = sampleTPS(ctx, meta.Port, meta.Password)
		// Do not attribute a sample to a run that exited or restarted during RCON.
		if obs.tpsKnown {
			after, current := readPID(path)
			if current != processRunning || after != id {
				obs.status, obs.tpsKnown = processUnknown, false
			} else {
				obs.stopping = hasStopMarker(dir, id)
				obs.tpsKnown = !obs.stopping
			}
		}
	}
	if status == processDead && !obs.stopping && (obs.run.pid == 0 || id == state.run) {
		obs.cleanStop = cleanShutdown(dir, id)
	}
	return obs
}

func hasStopMarker(dir string, id runID) bool {
	info, err := os.Lstat(filepath.Join(dir, "mcauto.stopped"))
	return err == nil && info.Mode().IsRegular() && !info.ModTime().Before(id.written)
}

var (
	consoleStart = regexp.MustCompile(`(?m)^===== (\S+) mcauto 启动( foreground)? =====\r?$`)
	shutdownLine = regexp.MustCompile(`(?mi)\[(?:Server thread|Server Shutdown Thread|Server Shutdown Hook)/INFO\](?: \[[^\]\r\n]*\])?: Stopping (?:the )?server[ \t]*\r?$`)
	fatalLine    = regexp.MustCompile(`(?mi)\[(?:Server thread|Server Watchdog)/(?:ERROR|FATAL)\][^\r\n]*(?:Encountered an unexpected exception|This crash report has been saved|A single server tick took|Watching Server)`)
)

func cleanShutdown(dir string, id runID) bool {
	// A bounded tail is sufficient for normal shutdown and does not copy logs
	// into notification payloads. If a tail lacks trustworthy evidence, default
	// to an unexpected exit rather than using lines from a prior invocation.
	logs := filepath.Join(dir, "logs")
	console := recentTail(filepath.Join(logs, "mcauto-console.log"), id.written)
	if starts := consoleStart.FindAllSubmatchIndex(console, -1); len(starts) != 0 {
		last := starts[len(starts)-1]
		start, err := time.Parse(time.RFC3339, string(console[last[2]:last[3]]))
		if err == nil && sameLaunch(start, id.written) {
			console = console[last[1]:]
		} else {
			// A later start may have rotated latest.log or appended newer lines.
			return false
		}
	} else {
		// Without a matching launch marker the bounded tail cannot prove
		// that its shutdown record belongs to this process.
		return false
	}
	latest := recentTail(filepath.Join(logs, "latest.log"), id.written)
	return !fatalLine.Match(console) && !fatalLine.Match(latest) && (shutdownLine.Match(console) || shutdownLine.Match(latest))
}

func sameLaunch(start, pidWritten time.Time) bool {
	delay := pidWritten.Sub(start)
	return delay >= 0 && delay <= 5*time.Second
}

func recentTail(path string, since time.Time) []byte {
	f, err := openRegular(path)
	if err != nil {
		return nil
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil || info.ModTime().Before(since) {
		return nil
	}
	const limit = 128 << 10
	offset := max(0, info.Size()-limit)
	if _, err := f.Seek(offset, io.SeekStart); err != nil {
		return nil
	}
	tail, err := io.ReadAll(io.LimitReader(f, limit))
	if err != nil {
		return nil
	}
	if offset != 0 {
		_, tail, _ = bytes.Cut(tail, []byte{'\n'})
	}
	return tail
}
