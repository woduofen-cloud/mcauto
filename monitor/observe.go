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
	home    string
	cfg     config
	logger  *log.Logger
	history *incidents
}

func (o observer) run(ctx context.Context) {
	states := make(map[string]instanceState)
	watches := make(map[string]*logWatch)
	baseline := true
	queue := make(chan delivery, 128)
	done := make(chan struct{})
	go func() {
		defer close(done)
		for ctx.Err() == nil {
			select {
			case <-ctx.Done():
				return
			case msg := <-queue:
				o.deliver(ctx, msg.name, msg.title, msg.body)
			}
		}
	}()
	defer func() { <-done }()
	enqueue := func(msg delivery) {
		select {
		case queue <- msg:
		default:
			o.logger.Print("通知积压，已跳过一条告警")
		}
	}
	timer := time.NewTimer(0)
	defer timer.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-timer.C:
			if o.scan(ctx, states, watches, baseline, enqueue) {
				baseline = false
			}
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

func (o observer) scan(ctx context.Context, states map[string]instanceState, watches map[string]*logWatch, baseline bool, enqueue func(delivery)) bool {
	root := filepath.Join(o.home, "servers")
	entries, err := os.ReadDir(root)
	if err != nil {
		if !errors.Is(err, os.ErrNotExist) {
			o.logger.Print("无法扫描服务端目录")
			return false
		}
		clear(states)
		clear(watches)
		return true
	}
	seen := make(map[string]bool, len(entries))
	for _, entry := range entries {
		if ctx.Err() != nil {
			return false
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
			return false
		}
		watch := watches[name]
		if watch == nil {
			watch = &logWatch{}
			watches[name] = watch
		}
		emit := func(alert logAlert) {
			o.history.record(name, string(alert.kind), alert.detail, time.Now())
			if o.cfg.enabled(name, alertKey(alert.kind)) {
				enqueue(delivery{name, "Minecraft · " + string(alert.kind), alert.detail})
			}
		}
		merged := watch.scan(dir, name, obs, baseline, time.Now(), o.cfg, o.history, emit)
		evt := state.update(obs, o.cfg.TPSThreshold, o.cfg.LowSamples)
		if state.wasRunning {
			states[name] = state
		} else {
			delete(states, name)
		}
		if evt != noEvent && !(evt == unexpectedExit && merged) {
			alert := o.alert(name, evt, obs.tps)
			o.history.record(name, alert.title, alert.body, time.Now())
			if o.cfg.enabled(name, map[event]string{unexpectedExit: alertCrash, lowTPS: alertLowTPS}[evt]) {
				enqueue(alert)
			}
		}
	}
	for name := range states {
		if !seen[name] {
			delete(states, name)
		}
	}
	for name := range watches {
		if !seen[name] {
			delete(watches, name)
		}
	}
	return true
}

// Some users name instances after server addresses. Do not forward the name
// when it contains an IPv4-like address, even if it passed safe-name checks.
var addressInName = regexp.MustCompile(`(?:^|[^0-9])[0-9]{1,3}(?:\.[0-9]{1,3}){3}(?:$|[^0-9])`)

type delivery struct{ name, title, body string }

func (o observer) alert(name string, evt event, tps float64) delivery {
	title := "Minecraft 服务端意外退出"
	body := "服务端进程意外退出，请在面板查看。"
	if evt == lowTPS {
		title = "Minecraft 服务端 TPS 持续偏低"
		body = fmt.Sprintf("TPS 连续 %d 次低于 %g，最近一次为 %g。", o.cfg.LowSamples, o.cfg.TPSThreshold, tps)
	}
	return delivery{name, title, body}
}

func (o observer) deliver(ctx context.Context, name, title, body string) {
	if addressInName.MatchString(name) {
		name = "（地址已隐藏）"
	}
	body = fmt.Sprintf("实例：%s\n时间：%s\n%s", name, time.Now().Format(time.RFC3339), body)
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
