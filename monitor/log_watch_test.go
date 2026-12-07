package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestLogWatchLaunchAndFaults(t *testing.T) {
	for _, tc := range []struct {
		name, log       string
		status          processStatus
		stopping, clean bool
		want            alertKind
		detail          string
	}{
		{"startup failure", "[Server thread/WARN]: Failed to bind to port 25565\n", processDead, false, true, startFailed, "端口绑定失败"},
		{"spawn still loading", "[Server thread/INFO]: Preparing spawn area: 0%\n", processRunning, false, false, startSlow, "可能仍在加载"},
		{"startup completes", "[Server thread/INFO]: Done (11.0s)! For help, type help\n", processRunning, false, false, "", ""},
		{"intentional stop", "", processDead, true, false, "", ""},
		{"JVM memory", "java.lang.OutOfMemoryError: Java heap space\n", processDead, false, false, outOfMemory, "Java 内存耗尽"},
		{"chunk save", "[Server thread/ERROR]: Failed to save chunk data at [0, 0]\n", processRunning, false, false, saveFailed, "写入存档失败"},
		{"level.dat", "[Server thread/ERROR]: Failed to read level.dat: NBT error\n", processDead, false, false, worldCorrupt, "level.dat"},
		{"JVM launch error", launchFailedLine + "\n", processDead, false, false, startFailed, "无法创建 Java 进程"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dir := t.TempDir()
			logDir := filepath.Join(dir, "logs")
			if err := os.Mkdir(logDir, 0700); err != nil {
				t.Fatal(err)
			}
			path := filepath.Join(logDir, "mcauto-console.log")
			start := time.Date(2026, 12, 7, 12, 0, 0, 0, time.UTC)
			appendLog(t, path, "[Server thread/ERROR]: Failed to read level.dat\n")
			var watch logWatch
			history := &incidents{}
			var got []logAlert
			emit := func(a logAlert) { got = append(got, a) }
			cfg := config{StartupTimeoutSeconds: 60}
			watch.scan(dir, "test", observation{status: processDead}, true, start, cfg, history, emit)
			appendLog(t, path, "===== "+start.Format(time.RFC3339Nano)+" mcauto 启动 =====\n"+tc.log)
			obs := observation{run: runID{pid: 1, written: start}, status: tc.status, stopping: tc.stopping, cleanStop: tc.clean}
			merged := watch.scan(dir, "test", obs, false, start.Add(time.Minute), cfg, history, emit)
			watch.scan(dir, "test", obs, false, start.Add(2*time.Minute), cfg, history, emit)
			if tc.want == "" {
				if len(got) != 0 {
					t.Fatalf("unexpected alert: %v", got)
				}
				return
			}
			if len(got) != 1 || got[0].kind != tc.want || !strings.Contains(got[0].detail, tc.detail) || (tc.status == processDead && !merged) {
				t.Fatalf("got %v, merged %t; want single %q", got, merged, tc.want)
			}
		})
	}
}

func TestRestartBetweenPolls(t *testing.T) {
	for _, tc := range []struct {
		name, end string
		want      bool
	}{
		{"unobserved exit", "", true},
		{"fatal cleanup", "[Server thread/ERROR]: Encountered an unexpected exception\n[Server thread/INFO]: Stopping server\n", true},
		{"planned restart", stopRequestedLine + "\n", false},
		{"clean shutdown", "[Server thread/INFO]: Stopping server\n", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			dir := t.TempDir()
			logs := filepath.Join(dir, "logs")
			if err := os.Mkdir(logs, 0700); err != nil {
				t.Fatal(err)
			}
			path := filepath.Join(logs, "mcauto-console.log")
			start := time.Now().UTC().Truncate(time.Second)
			marker := func(at time.Time) string { return "===== " + at.Format(time.RFC3339) + " mcauto 启动 =====\n" }
			appendLog(t, path, marker(start)+"[Server thread/INFO]: Done (1.0s)!\n")
			watch := &logWatch{}
			history := &incidents{}
			cfg := config{StartupTimeoutSeconds: 60}
			first := observation{run: runID{pid: 1, written: start}, status: processRunning}
			var got []logAlert
			emit := func(a logAlert) { got = append(got, a) }
			watch.scan(dir, "test", first, true, start, cfg, history, emit)
			restart := start.Add(10 * time.Second)
			appendLog(t, path, tc.end+marker(restart))
			second := observation{run: runID{pid: 2, written: restart}, status: processRunning}
			watch.scan(dir, "test", second, false, restart, cfg, history, emit)
			if tc.want && (len(got) != 1 || got[0].kind != logUnexpectedExit) || !tc.want && len(got) != 0 {
				t.Fatalf("restart alerts: %v", got)
			}
		})
	}
}

func TestBatchedAuthenticationLogsUseEventTime(t *testing.T) {
	now := time.Date(2026, 12, 7, 0, 0, 25, 0, time.UTC)
	watch := logWatch{ready: true}
	cfg := config{AuthAlerts: true}
	var got []logAlert
	emit := func(a logAlert) { got = append(got, a) }
	for _, at := range []string{"23:48:00", "23:59:50", "00:00:05", "00:00:20"} {
		watch.line("test", "["+at+"] [User Authenticator #1/ERROR]: Couldn't verify username because servers are unavailable", now, cfg, &incidents{}, emit)
	}
	if len(got) != 1 || got[0].kind != authUnavailable {
		t.Fatalf("authentication alerts: %v", got)
	}
}

func TestOptionalAlertsAreGroupedAndScoped(t *testing.T) {
	start := time.Date(2026, 12, 7, 12, 0, 0, 0, time.UTC)
	var a, b logWatch
	a.ready, b.ready = true, true
	history := &incidents{}
	cfg := config{RepeatedPluginAlerts: map[string]bool{"enabled": true}}
	var got []logAlert
	emit := func(x logAlert) { got = append(got, x) }
	plugin := "[Server thread/ERROR]: Could not pass event PlayerJoinEvent to Example v1.0"
	auth := "[User Authenticator #1/ERROR]: Authentication servers are down. Please try again later, sorry!"
	noise := "[Server thread/INFO]: <player> Failed to save chunk data"
	for _, elapsed := range []time.Duration{0, 15 * time.Second, 30 * time.Second} {
		now := start.Add(elapsed)
		a.line("enabled", plugin, now, cfg, history, emit)
		b.line("disabled", plugin, now, cfg, history, emit)
		a.line("enabled", auth, now, cfg, history, emit)
		a.line("enabled", noise, now, cfg, history, emit)
	}
	if rows := history.recent(); len(rows) != 2 || rows[0].Count != 3 || rows[1].Count != 3 || rows[0].Component != "Example" {
		t.Fatalf("bad incident grouping: %v", rows)
	}
	if len(got) != 1 || got[0].kind != pluginError {
		t.Fatalf("unexpected pushes: %v", got)
	}
	cfg.AuthAlerts = true
	for _, elapsed := range []time.Duration{0, 15 * time.Second, 30 * time.Second, 45 * time.Second} {
		a.line("enabled", auth, start.Add(time.Minute+elapsed), cfg, history, emit)
	}
	if len(got) != 2 || got[1].kind != authUnavailable {
		t.Fatalf("unexpected pushes: %v", got)
	}
}

func TestLogCursorPartialAndRotation(t *testing.T) {
	path := filepath.Join(t.TempDir(), "latest.log")
	var cursor logCursor
	appendLog(t, path, "historical partial")
	cursor.read(path, true, nil)
	var lines []string
	line := func(s string) { lines = append(lines, s) }
	appendLog(t, path, " ignored\nnew par")
	cursor.read(path, false, line)
	appendLog(t, path, "tial\n")
	cursor.read(path, false, line)
	if err := os.Rename(path, path+".old"); err != nil {
		t.Fatal(err)
	}
	appendLog(t, path, "after rotation\n")
	cursor.read(path, false, line)
	if got := strings.Join(lines, ","); got != "new partial,after rotation" {
		t.Fatalf("lines: %s", got)
	}
}

func appendLog(t *testing.T, path, text string) {
	t.Helper()
	f, err := os.OpenFile(path, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0600)
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	if _, err = f.WriteString(text); err != nil {
		t.Fatal(err)
	}
}
