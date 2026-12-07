package main

import (
	"context"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestDisabledAlertStillAppearsInHistory(t *testing.T) {
	home := t.TempDir()
	paths := make(map[string]string)
	for _, name := range []string{"alpha", "beta"} {
		dir := filepath.Join(home, "servers", name)
		logs := filepath.Join(dir, "logs")
		if err := os.MkdirAll(logs, 0700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(dir, "mcauto.json"), []byte("{}"), 0600); err != nil {
			t.Fatal(err)
		}
		paths[name] = filepath.Join(logs, "mcauto-console.log")
	}
	o := observer{home: home, history: &incidents{}, cfg: config{
		AlertSettings: map[string]map[string]bool{"alpha": {alertOOM: false}},
	}}
	states := make(map[string]instanceState)
	watches := make(map[string]*logWatch)
	var sent []delivery
	enqueue := func(msg delivery) { sent = append(sent, msg) }
	o.scan(context.Background(), states, watches, true, enqueue)
	for _, path := range paths {
		appendLog(t, path, "===== "+time.Now().Format(time.RFC3339Nano)+" mcauto 启动 =====\njava.lang.OutOfMemoryError: Java heap space\n")
	}
	o.scan(context.Background(), states, watches, false, enqueue)
	if rows := o.history.recent(); len(rows) != 2 || rows[0].Instance != "beta" || rows[1].Instance != "alpha" {
		t.Fatalf("expected both instances in history, got %+v", rows)
	}
	if len(sent) != 1 || sent[0].name != "beta" {
		t.Fatalf("expected a notification only for beta, got %+v", sent)
	}
}

func TestObservationTransitions(t *testing.T) {
	first := runID{42, time.Unix(100, 0)}
	second := runID{42, time.Unix(200, 0)} // Reuse of the same PID, but a new startup.
	low := observation{run: first, status: processRunning, tps: 10, tpsKnown: true}
	unknown := observation{run: first, status: processRunning}
	healthy := observation{run: first, status: processRunning, tps: 15, tpsKnown: true}
	dead := observation{run: first, status: processDead}
	missing := observation{status: processDead}
	newLow := observation{run: second, status: processRunning, tps: 0, tpsKnown: true}
	stopping := observation{run: second, status: processRunning, stopping: true}
	markedDead := observation{status: processDead, stopping: true}
	cleanDead := observation{status: processDead, cleanStop: true}

	for _, test := range []struct {
		name   string
		inputs []observation
		want   []event
	}{
		{"historical PID", []observation{dead, dead, missing}, []event{noEvent, noEvent, noEvent}},
		{"needs consecutive known values", []observation{low, unknown, low, low}, []event{noEvent, noEvent, noEvent, lowTPS}},
		{"deduped until recovery", []observation{low, low, unknown, low, low, healthy, low, low}, []event{noEvent, lowTPS, noEvent, noEvent, noEvent, noEvent, noEvent, lowTPS}},
		{"new run resets and known zero counts", []observation{low, newLow, newLow}, []event{noEvent, noEvent, lowTPS}},
		{"crash once per observed run", []observation{low, dead, dead, newLow, missing, missing}, []event{noEvent, unexpectedExit, noEvent, noEvent, unexpectedExit, noEvent}},
		{"PID rewrite and loss", []observation{low, {}, missing}, []event{noEvent, noEvent, unexpectedExit}},
		{"manual stop", []observation{newLow, stopping, markedDead}, []event{noEvent, noEvent, noEvent}},
		{"shutdown log", []observation{newLow, cleanDead}, []event{noEvent, noEvent}},
	} {
		t.Run(test.name, func(t *testing.T) {
			var state instanceState
			for i, input := range test.inputs {
				if got := state.update(input, 15, 2); got != test.want[i] {
					t.Errorf("sample %d: got %d, want %d", i, got, test.want[i])
				}
			}
		})
	}
}

func TestParseTPS(t *testing.T) {
	for _, test := range []struct {
		reply string
		value float64
		known bool
	}{
		{"TPS from last 1m, 5m, 15m: §a*18.43, 19.89, 20.0", 18.43, true},
		{"TPS: 0.00", 0, true},
		{"TPS from last 1m, 5m, 15m:", 0, false},
		{"Unknown or incomplete command, see below for error\ntps<--[HERE]", 0, false},
		{"[⚡] TPS from last 5s, 10s, 1m, 5m, 15m:\n[⚡] 13.4, 19.32, 19.85, 20.0, 20.0\n[⚡] Tick durations (min/med/95%ile/max ms)", 19.85, true},
		{"Tick time: 14.72 ms", 0, false},
		{"TPS: -1, 20, 20", 0, false},
		{"TPS: 12 players online", 0, false},
	} {
		t.Run(test.reply, func(t *testing.T) {
			value, known := parseTPS(test.reply)
			if value != test.value || known != test.known {
				t.Fatalf("got (%v, %t), want (%v, %t)", value, known, test.value, test.known)
			}
		})
	}
}
