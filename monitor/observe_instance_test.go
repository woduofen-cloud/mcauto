package main

import (
	"context"
	"os"
	"path/filepath"
	"strconv"
	"testing"
	"time"
)

func TestShutdownEvidence(t *testing.T) {
	pidTime := time.Date(2026, 12, 6, 0, 0, 1, 0, time.UTC)
	previous := "===== 2026-12-05T22:00:00Z mcauto 启动 =====\n"
	current := "===== 2026-12-06T00:00:00Z mcauto 启动 =====\n"
	later := "===== 2026-12-06T00:00:10Z mcauto 启动 =====\n"
	clean := "[00:00:02] [Server thread/INFO]: Stopping server\n"
	fatal := "[00:00:02] [Server thread/ERROR]: Encountered an unexpected exception\n"
	for _, tc := range []struct {
		name        string
		console     string
		latest      string
		staleLatest bool
		want        bool
	}{
		{"current console", current + clean, "", false, true},
		{"foreground latest", current, clean, false, true},
		{"prior clean stop", previous + clean + current, "", false, false},
		{"only prior launch in tail", previous + clean, "", false, false},
		{"no launch evidence", clean, "", false, false},
		{"stale latest", current, clean, true, false},
		{"cleanup after crash", current + fatal + clean, "", false, false},
		{"subsequent invocation", later + clean, clean, false, false},
		{"misleading chat", current + "[Server thread/INFO]: <user> Stopping server\n", "", false, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dir := t.TempDir()
			logs := filepath.Join(dir, "logs")
			if err := os.Mkdir(logs, 0700); err != nil {
				t.Fatal(err)
			}
			writeFileAt(t, filepath.Join(logs, "mcauto-console.log"), tc.console, pidTime.Add(time.Minute))
			latestTime := pidTime.Add(time.Minute)
			if tc.staleLatest {
				latestTime = pidTime.Add(-time.Minute)
			}
			writeFileAt(t, filepath.Join(logs, "latest.log"), tc.latest, latestTime)
			if got := cleanShutdown(dir, runID{pid: 42, written: pidTime}); got != tc.want {
				t.Errorf("cleanShutdown = %t, want %t", got, tc.want)
			}
		})
	}
}

func TestInspectRunningAndMarkedStop(t *testing.T) {
	dir := t.TempDir()
	pidPath := filepath.Join(dir, "mcauto.pid")
	marker := filepath.Join(dir, "mcauto.stopped")
	pidTime := time.Date(2026, 12, 6, 0, 0, 1, 0, time.UTC)
	writeFileAt(t, pidPath, strconv.Itoa(os.Getpid()), pidTime)
	writeFileAt(t, marker, "planned stop of old process", pidTime.Add(-time.Minute))
	obs := inspectInstance(context.Background(), dir, instanceMeta{}, instanceState{})
	if obs.status != processRunning || obs.tpsKnown || obs.stopping {
		t.Fatalf("unexpected running observation: %#v", obs)
	}
	state := instanceState{run: obs.run, wasRunning: true}
	writeFileAt(t, marker, "planned stop", pidTime.Add(time.Minute))
	if err := os.Remove(pidPath); err != nil {
		t.Fatal(err)
	}
	obs = inspectInstance(context.Background(), dir, instanceMeta{}, state)
	if obs.status != processDead || !obs.stopping || state.update(obs, 15, 3) != noEvent {
		t.Fatalf("unexpected stopped observation: %#v", obs)
	}
}

func writeFileAt(t *testing.T, path, text string, at time.Time) {
	t.Helper()
	if err := os.WriteFile(path, []byte(text), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.Chtimes(path, at, at); err != nil {
		t.Fatal(err)
	}
}
