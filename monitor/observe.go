package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"os"
	"path/filepath"
	"regexp"
	"time"
)

type event uint8

const (
	noEvent event = iota
	lowTPS
	unexpectedExit
)

type observation struct {
	run                 runID
	status              processStatus
	stopping, cleanStop bool
	tps                 float64
	tpsKnown            bool
}

type instanceState struct {
	run        runID
	wasRunning bool
	stopping   bool
	lowCount   int
	lowAlerted bool
}

func (s *instanceState) update(obs observation, threshold float64, required int) event {
	switch obs.status {
	case processUnknown:
		s.lowCount = 0
		return noEvent
	case processDead:
		crash := s.wasRunning && (obs.run.pid == 0 || obs.run == s.run) && !s.stopping && !obs.stopping && !obs.cleanStop
		*s = instanceState{}
		if crash {
			return unexpectedExit
		}
		return noEvent
	}
	if s.run != obs.run {
		*s = instanceState{run: obs.run}
	}
	s.wasRunning = true
	s.stopping = s.stopping || obs.stopping
	if s.stopping || !obs.tpsKnown {
		s.lowCount = 0
		return noEvent
	}
	if obs.tps >= threshold {
		s.lowCount, s.lowAlerted = 0, false
		return noEvent
	}
	if !s.lowAlerted {
		s.lowCount++
		if s.lowCount >= required {
			s.lowAlerted = true
			return lowTPS
		}
	}
	return noEvent
}

type observer struct {
	home   string
	cfg    config
	logger *log.Logger
}

func (o observer) run(ctx context.Context) {
	states := make(map[string]instanceState)
	timer := time.NewTimer(0)
	defer timer.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-timer.C:
			o.scan(ctx, states)
			timer.Reset(time.Duration(o.cfg.IntervalSeconds) * time.Second)
		}
	}
}

var instanceName = regexp.MustCompile(`^[a-zA-Z0-9_][a-zA-Z0-9._-]{0,63}$`)

type instanceMeta struct {
	Port     int    `json:"rcon_port"`
	Password string `json:"rcon_password"`
}

func loadInstance(path string) (instanceMeta, bool) {
	f, err := openRegular(filepath.Join(path, "mcauto.json"))
	if err != nil {
		return instanceMeta{}, false
	}
	defer f.Close()
	data, err := io.ReadAll(io.LimitReader(f, 1<<20))
	var meta *instanceMeta
	if err != nil || len(data) == 1<<20 || json.Unmarshal(data, &meta) != nil || meta == nil {
		return instanceMeta{}, false
	}
	return *meta, true
}

func (o observer) scan(ctx context.Context, states map[string]instanceState) {
	root := filepath.Join(o.home, "servers")
	entries, err := os.ReadDir(root)
	if err != nil {
		if !errors.Is(err, os.ErrNotExist) {
			o.logger.Print("无法扫描服务端目录")
			return
		}
		clear(states)
		return
	}
	seen := make(map[string]bool, len(entries))
	for _, entry := range entries {
		if ctx.Err() != nil {
			return
		}
		name := entry.Name()
		if !entry.IsDir() || !instanceName.MatchString(name) {
			continue
		}
		seen[name] = true
		dir := filepath.Join(root, name)
		meta, ok := loadInstance(dir)
		state := states[name]
		if !ok {
			// Metadata is written in place by mcauto; a malformed read may be transient.
			if state.wasRunning {
				state.update(observation{}, o.cfg.TPSThreshold, o.cfg.LowSamples)
				states[name] = state
			}
			continue
		}
		obs := inspectInstance(ctx, dir, meta, state)
		if ctx.Err() != nil {
			return
		}
		evt := state.update(obs, o.cfg.TPSThreshold, o.cfg.LowSamples)
		if state.wasRunning {
			states[name] = state
		} else {
			delete(states, name)
		}
		if evt != noEvent {
			o.alert(ctx, name, evt, obs.tps)
		}
	}
	for name := range states {
		if !seen[name] {
			delete(states, name)
		}
	}
}

// Some users name instances after server addresses. Do not forward the name
// when it contains an IPv4-like address, even if it passed safe-name checks.
var addressInName = regexp.MustCompile(`(?:^|[^0-9])[0-9]{1,3}(?:\.[0-9]{1,3}){3}(?:$|[^0-9])`)

func (o observer) alert(ctx context.Context, name string, evt event, tps float64) {
	if addressInName.MatchString(name) {
		name = "（地址已隐藏）"
	}
	title := "Minecraft 服务端意外退出"
	body := fmt.Sprintf("实例 %s 的服务端进程意外退出，请在面板查看。", name)
	if evt == lowTPS {
		title = "Minecraft 服务端 TPS 持续偏低"
		body = fmt.Sprintf("实例 %s 的 TPS 连续 %d 次低于 %g，最近一次为 %g。", name, o.cfg.LowSamples, o.cfg.TPSThreshold, tps)
	}
	for _, channel := range [...]struct {
		name    string
		enabled bool
	}{
		{"pushplus", o.cfg.PushPlus.Token != ""}, {"smtp", o.cfg.SMTP.Host != ""},
	} {
		if !channel.enabled || ctx.Err() != nil {
			continue
		}
		sendCtx, cancel := context.WithTimeout(ctx, 10*time.Second)
		err := o.cfg.send(sendCtx, channel.name, title, body)
		cancel()
		if err != nil && ctx.Err() == nil {
			o.logger.Printf("%s 通知发送失败：%s", channel.name, err)
		}
	}
}
