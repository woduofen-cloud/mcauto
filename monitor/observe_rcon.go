package main

import (
	"context"
	"encoding/binary"
	"errors"
	"io"
	"net"
	"regexp"
	"strconv"
	"strings"
	"time"
)

var (
	formatCodes = regexp.MustCompile(`(?i)§[0-9a-fk-orx]|\x1b\[[0-9;]*m`)
	tpsHeading  = regexp.MustCompile(`(?i)^\s*(?:TPS(?:\s+(?:from\s+last|over\s+(?:the\s+)?last|\(last)\s+([^:\r\n]+))?|当前\s*TPS)\s*[:：]\s*(.*)$`)
	tpsValues   = regexp.MustCompile(`^\s*\*?[0-9]+(?:\.[0-9]+)?(?:\s*,\s*\*?[0-9]+(?:\.[0-9]+)?){0,7}\s*$`)
)

func parseTPS(reply string) (float64, bool) {
	next := false
	window := 0
	for _, line := range strings.Split(formatCodes.ReplaceAllString(reply, ""), "\n") {
		line = strings.TrimSpace(line)
		line = strings.TrimSpace(strings.TrimPrefix(line, "[⚡]"))
		if line == "" {
			continue
		}
		if fields := tpsHeading.FindStringSubmatch(line); fields != nil {
			window = 0
			for i, period := range strings.Split(fields[1], ",") {
				if strings.EqualFold(strings.TrimSpace(strings.TrimSuffix(period, ")")), "1m") {
					window = i
					break
				}
			}
			line = fields[2]
			next = true
			if line == "" {
				continue
			}
		}
		if next {
			if tpsValues.MatchString(line) {
				values := strings.Split(line, ",")
				if window >= len(values) {
					return 0, false
				}
				value, err := strconv.ParseFloat(strings.TrimPrefix(strings.TrimSpace(values[window]), "*"), 64)
				if err == nil && value <= 20 {
					return value, true
				}
			}
			next = false
		}
	}
	return 0, false
}

func sampleTPS(parent context.Context, port int, password string) (float64, bool) {
	if port < 1 || port > 65535 || password == "" || len(password) > 1024 || strings.ContainsRune(password, 0) {
		return 0, false
	}
	ctx, cancel := context.WithTimeout(parent, 2*time.Second)
	defer cancel()
	conn, err := (&net.Dialer{}).DialContext(ctx, "tcp4", net.JoinHostPort("127.0.0.1", strconv.Itoa(port)))
	if err != nil {
		return 0, false
	}
	defer conn.Close()
	stop := context.AfterFunc(ctx, func() { _ = conn.Close() })
	defer stop()
	deadline, _ := ctx.Deadline()
	if conn.SetDeadline(deadline) != nil || writeRCON(conn, 1, 3, password) != nil {
		return 0, false
	}
	if _, err := readRCON(conn, 1, 2); err != nil {
		return 0, false
	}
	for i, cmd := range [...]string{"tps", "spark tps"} {
		id := uint32(i + 2)
		if writeRCON(conn, id, 2, cmd) != nil {
			return 0, false
		}
		reply, err := readRCON(conn, id, 0)
		if err != nil {
			return 0, false
		}
		if tps, ok := parseTPS(reply); ok {
			return tps, true
		}
	}
	return 0, false
}

func writeRCON(w io.Writer, id, kind uint32, body string) error {
	packet := make([]byte, 14+len(body))
	binary.LittleEndian.PutUint32(packet, uint32(len(packet)-4))
	binary.LittleEndian.PutUint32(packet[4:], id)
	binary.LittleEndian.PutUint32(packet[8:], kind)
	copy(packet[12:], body)
	n, err := w.Write(packet)
	if err == nil && n != len(packet) {
		return io.ErrShortWrite
	}
	return err
}

func readRCON(r io.Reader, wantID, wantKind uint32) (string, error) {
	var size [4]byte
	var packet [8192]byte
	for range 8 {
		if _, err := io.ReadFull(r, size[:]); err != nil {
			return "", err
		}
		n := binary.LittleEndian.Uint32(size[:])
		if n < 10 || n > uint32(len(packet)) {
			break
		}
		if _, err := io.ReadFull(r, packet[:n]); err != nil {
			return "", err
		}
		id := binary.LittleEndian.Uint32(packet[:])
		kind := binary.LittleEndian.Uint32(packet[4:])
		if id == ^uint32(0) && kind == 2 {
			break
		} // Authentication rejected.
		if id == wantID && kind == wantKind && packet[n-2] == 0 && packet[n-1] == 0 {
			return string(packet[8 : n-2]), nil
		}
	}
	return "", errors.New("RCON 响应无效")
}
