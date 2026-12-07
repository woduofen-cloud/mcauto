package main

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"log"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"
)

func TestCommandJSON(t *testing.T) {
	const secret = "must-not-appear"
	for _, tc := range []struct {
		args  []string
		input string
		ok    bool
	}{
		{[]string{"validate"}, `{"pushplus":{"token":"test-token"}}`, true},
		{[]string{"validate"}, `{"unknown":"` + secret + `"}`, false},
		{[]string{"validate", "--" + secret}, "", false},
		{[]string{"test", "--channel", secret}, "", false},
		{[]string{"test", "--channel", "smtp"}, `{"pushplus":{"token":"` + secret + `"}}`, false},
	} {
		var stdout, stderr bytes.Buffer
		code := command(context.Background(), tc.args, strings.NewReader(tc.input), &stdout, &stderr)
		var got result
		if err := json.Unmarshal(stdout.Bytes(), &got); err != nil {
			t.Fatalf("stdout did not contain a single JSON response: %v", err)
		}
		if got.OK != tc.ok || (code == 0) != tc.ok || got.Detail == "" || stderr.Len() != 0 {
			t.Errorf("unexpected result %#v with exit code %d", got, code)
		}
		if strings.Contains(stdout.String(), secret) || strings.Contains(stderr.String(), secret) {
			t.Fatal("command disclosed its input")
		}
	}
}

func TestControlHandler(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	for _, tc := range []struct {
		method, path, auth string
		code               int
	}{
		{"GET", "/status", "", 401},
		{"POST", "/stop", "Bearer wrong", 401},
		{"GET", "/stop", "Bearer secret", 405},
		{"POST", "/status", "Bearer secret", 405},
		{"GET", "/status", "Bearer secret", 200},
		{"POST", "/stop", "Bearer secret", 200},
	} {
		r := httptest.NewRequest(tc.method, tc.path, nil)
		r.Header.Set("Authorization", tc.auth)
		w := httptest.NewRecorder()
		controlHandler(controlInfo{PID: 42, Token: "secret"}, cancel, &incidents{}).ServeHTTP(w, r)
		if w.Code != tc.code || strings.Contains(w.Body.String(), "secret") {
			t.Fatalf("%s %s: unexpected response %d", tc.method, tc.path, w.Code)
		}
		if tc.path == "/status" && tc.code == 200 {
			var got struct {
				Running bool
				PID     int
			}
			if err := json.Unmarshal(w.Body.Bytes(), &got); err != nil || !got.Running || got.PID != 42 {
				t.Fatal("unexpected status JSON")
			}
		}
		if stopped := ctx.Err() != nil; stopped != (tc.path == "/stop" && tc.code == 200) {
			t.Fatal("unexpected stop state")
		}
	}
}

func TestRunPublishesAndStops(t *testing.T) {
	home := t.TempDir()
	dir := filepath.Join(home, "monitor")
	if err := os.Mkdir(dir, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "config.json"), []byte(`{"pushplus":{"token":"test-token"}}`), 0600); err != nil {
		t.Fatal(err)
	}
	control := filepath.Join(dir, "control.json")
	if err := os.WriteFile(control, []byte(`{"port":1,"token":"stale-token","pid":1}`), 0600); err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	logger := log.New(io.Discard, "", 0)
	done := make(chan error, 1)
	go func() { done <- run(ctx, home, logger) }()
	ticker := time.NewTicker(10 * time.Millisecond)
	defer ticker.Stop()
	var info controlInfo
	for info.PID != os.Getpid() {
		select {
		case err := <-done:
			t.Fatalf("run exited before publishing control: %v", err)
		case <-ctx.Done():
			t.Fatal("control file was not published")
		case <-ticker.C:
			if data, err := os.ReadFile(control); err == nil && json.Unmarshal(data, &info) != nil {
				t.Fatal("control file was published partially")
			}
		}
	}
	if info.Port == 0 || len(info.Token) < 40 || info.Token == "stale-token" {
		t.Fatal("invalid control information")
	}
	if err := run(ctx, home, logger); err == nil {
		t.Fatal("second daemon acquired the singleton lock")
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, "http://127.0.0.1:"+strconv.Itoa(info.Port)+"/stop", nil)
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Authorization", "Bearer "+info.Token)
	client := http.Client{Transport: &http.Transport{}}
	defer client.CloseIdleConnections()
	res, err := client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	body, err := io.ReadAll(res.Body)
	res.Body.Close()
	if err != nil || res.StatusCode != 200 || string(body) != "{}\n" {
		t.Fatal("stop response did not complete")
	}
	select {
	case err := <-done:
		if err != nil {
			t.Fatal(err)
		}
	case <-ctx.Done():
		t.Fatal("daemon did not stop")
	}
	if _, err := os.Stat(control); !os.IsNotExist(err) {
		t.Fatal("control file was not removed")
	}
	lock, err := acquireSingleton(filepath.Join(dir, "run.lock"))
	if err != nil {
		t.Fatal(err)
	}
	lock.Close()
}
