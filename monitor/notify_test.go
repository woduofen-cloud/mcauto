package main

import (
	"context"
	"io"
	"net/http"
	"strings"
	"testing"
)

type roundTripFunc func(*http.Request) (*http.Response, error)

func (f roundTripFunc) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func TestReadConfigDefaultsAndStrictSchema(t *testing.T) {
	cfg, err := readConfig(strings.NewReader(`{"pushplus":{"token":"token"}}`))
	if err != nil {
		t.Fatalf("readConfig: %v", err)
	}
	if cfg.IntervalSeconds != 10 || cfg.TPSThreshold != 15 || cfg.LowSamples != 3 || cfg.PushPlus.Token != "token" {
		t.Fatalf("unexpected defaults: %+v", cfg)
	}
	if _, err := readConfig(strings.NewReader(`{"pushplus":{"token":"token"},"unknown":1}`)); err == nil {
		t.Fatal("unknown field accepted")
	}
	if _, err := readConfig(strings.NewReader(`{"pushplus":{"token":"token"},"interval_seconds":4}`)); err == nil {
		t.Fatal("out-of-range interval accepted")
	}
}

func TestAlertSettingsRejectInvalidInputs(t *testing.T) {
	for _, extra := range []string{
		`"startup_timeout_seconds":59`, `"auth_alerts":"true"`,
		`"repeated_plugin_alerts":["../test"]`, `"repeated_plugin_alerts":["test","test"]`,
		`"alert_settings":{"test":{"crash":true,"crash":false}}`,
		`"alert_settings":{"test":{},"test":{}}`, `"alert_settings":{"test":{"tps":false}}`,
		`"alert_settings":{"test":{"crash":null}}`,
	} {
		if _, err := readConfig(strings.NewReader(`{"pushplus":{"token":"fixture"},` + extra + `}`)); err == nil {
			t.Errorf("accepted invalid setting: %s", extra)
		}
	}
}

func TestPerInstanceAlertOverrides(t *testing.T) {
	cfg, err := readConfig(strings.NewReader(`{"pushplus":{"token":"fixture"},"auth_alerts":true,"repeated_plugin_alerts":["alpha"],"alert_settings":{"alpha":{"crash":false,"auth":false},"beta":{"plugin":true}}}`))
	if err != nil {
		t.Fatal(err)
	}
	if cfg.enabled("alpha", alertCrash) || !cfg.enabled("beta", alertCrash) || !cfg.enabled("alpha", alertOOM) {
		t.Fatal("per-instance settings changed other alerts")
	}
	if cfg.enabled("alpha", alertAuth) || !cfg.enabled("beta", alertAuth) || !cfg.enabled("alpha", alertPlugin) || !cfg.enabled("beta", alertPlugin) || cfg.enabled("new", alertPlugin) {
		t.Fatal("legacy settings and per-instance overrides have incorrect precedence")
	}
}

func TestPushPlusRequestAndAcceptedResponse(t *testing.T) {
	var got http.Request
	var body string
	transport := roundTripFunc(func(r *http.Request) (*http.Response, error) {
		got = *r
		data, _ := io.ReadAll(r.Body)
		body = string(data)
		return &http.Response{StatusCode: http.StatusOK, Body: io.NopCloser(strings.NewReader(`{"code":200}`)), Header: make(http.Header), Request: r}, nil
	})
	cfg := pushPlusConfig{Token: "secret", Topic: "topic"}
	if err := cfg.send(context.Background(), transport, "标题", "正文"); err != nil {
		t.Fatalf("send: %v", err)
	}
	if got.URL.String() != pushPlusURL || got.Method != http.MethodPost || got.Header.Get("Content-Type") != "application/json" {
		t.Fatalf("unexpected request: %s %s %s", got.Method, got.URL, got.Header.Get("Content-Type"))
	}
	if !strings.Contains(body, `"token":"secret"`) || !strings.Contains(body, `"topic":"topic"`) || !strings.Contains(body, "标题") {
		t.Fatalf("unexpected JSON body: %s", body)
	}
}

func TestPushPlusErrorsDoNotExposeResponse(t *testing.T) {
	const upstreamSecret = "upstream-private-token"
	transport := roundTripFunc(func(r *http.Request) (*http.Response, error) {
		return &http.Response{StatusCode: http.StatusOK, Body: io.NopCloser(strings.NewReader(`{"code":500,"msg":"` + upstreamSecret + `"}`)), Header: make(http.Header), Request: r}, nil
	})
	err := (pushPlusConfig{Token: "local-secret"}).send(context.Background(), transport, "title", "body")
	if err == nil || strings.Contains(err.Error(), upstreamSecret) || strings.Contains(err.Error(), "local-secret") {
		t.Fatalf("unsafe or missing provider error: %v", err)
	}
}

func TestSMTPMessageUsesUTF8AndSafeHeaders(t *testing.T) {
	var out strings.Builder
	cfg := smtpConfig{Sender: "sender@example.test", Recipient: "recipient@example.test"}
	if err := cfg.writeMessage(&out, "=?UTF-8?B?5pel5pys6Kqe?=", "中文正文"); err != nil {
		t.Fatal(err)
	}
	message := out.String()
	if !strings.Contains(message, "Content-Type: text/plain; charset=UTF-8") || !strings.Contains(message, "=?UTF-8?B?5pel5pys6Kqe?=") {
		t.Fatalf("missing UTF-8 message headers: %s", message)
	}
	if strings.Contains(message, "\r\nBcc:") || strings.Contains(message, "\nBcc:") {
		t.Fatal("unexpected header injection")
	}
}

func TestSMTPRejectsHeaderInjection(t *testing.T) {
	if _, err := smtpSubject("ok\r\nBcc: victim@example.test"); err == nil {
		t.Fatal("header injection accepted")
	}
}
