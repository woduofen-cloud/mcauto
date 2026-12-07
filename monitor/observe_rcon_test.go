package main

import (
	"context"
	"errors"
	"net"
	"testing"
	"time"
)

func TestRCONUsesFixedLoopbackCommands(t *testing.T) {
	listener, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	done := make(chan error, 1)
	go func() {
		conn, err := listener.Accept()
		if err == nil {
			defer conn.Close()
			err = serveTPSFixture(conn)
		}
		done <- err
	}()
	got, known := sampleTPS(context.Background(), listener.Addr().(*net.TCPAddr).Port, "local-fixture")
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	if !known || got != 12.19 {
		t.Fatalf("sampleTPS = %g, %t", got, known)
	}
}

func serveTPSFixture(conn net.Conn) error {
	if err := conn.SetDeadline(time.Now().Add(3 * time.Second)); err != nil {
		return err
	}
	for i, step := range [...]struct {
		command, reply    string
		request, response uint32
	}{
		{"local-fixture", "", 3, 2},
		{"tps", "Unknown or incomplete command", 2, 0},
		{"spark tps", "TPS from last 5s, 10s, 1m, 5m, 15m:\n18.5, 19.3, 12.19, 20, 20", 2, 0},
	} {
		id := uint32(i + 1)
		command, err := readRCON(conn, id, step.request)
		if err != nil {
			return err
		}
		if command != step.command {
			return errors.New("unexpected RCON command")
		}
		if err := writeRCON(conn, id, step.response, step.reply); err != nil {
			return err
		}
	}
	return nil
}
