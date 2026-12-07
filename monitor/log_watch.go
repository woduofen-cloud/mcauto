package main

import (
	"path/filepath"
	"time"
)

const launchFailedLine = "===== mcauto JVM launch failed ====="
const stopRequestedLine = "===== mcauto JVM stop requested ====="

func (s *logWatch) scan(dir, name string, obs observation, baseline bool, now time.Time, cfg config, history *incidents, emit func(logAlert)) bool {
	logs := filepath.Join(dir, "logs")
	console := filepath.Join(logs, "mcauto-console.log")
	latest := filepath.Join(logs, "latest.log")
	if baseline {
		// Prime both cursors without replaying incidents. Only identify the
		// active stream for an instance that was already running.
		s.console.read(console, true, nil)
		s.latest.read(latest, true, nil)
		s.finished = obs.status == processDead
		if obs.status == processRunning {
			s.useLatest = true
			tail := recentTail(console, time.Time{})
			if matches := consoleStart.FindAllSubmatchIndex(tail, -1); len(matches) > 0 {
				last := matches[len(matches)-1]
				when, err := time.Parse(time.RFC3339, string(tail[last[2]:last[3]]))
				if err == nil && sameLaunch(when, obs.run.written) {
					s.phaseSince = when
					s.useLatest = last[4] >= 0
					s.ready = hasReadyLine(string(tail[last[1]:]))
					if s.useLatest {
						s.ready = hasReadyLine(string(recentTail(latest, when)))
					}
				}
			}
			s.ready = s.ready || obs.tpsKnown
		}
		return false
	}
	started := false
	if gap := s.console.read(console, false, func(line string) {
		if m := consoleStart.FindStringSubmatch(line); m != nil {
			when, err := time.Parse(time.RFC3339, m[1])
			if err == nil && when.After(s.phaseSince) {
				if !s.finished && !s.stopped {
					switch {
					case s.ready && (s.fatal || (!s.useLatest && !s.cleanStop)) && !s.recentCritical(now):
						s.send(now, logUnexpectedExit, "上一次运行意外退出，实例已开始重新启动。", emit)
					case s.readyKnown && !s.ready && !s.critical && !s.timeoutSent && (!s.cleanStop || s.startupCause != ""):
						s.fail(now, s.startupCause, emit)
					}
				}
				s.start(when, m[2] != "")
				started = true
			}
			return
		}
		if line == stopRequestedLine {
			s.stopped = true
			return
		}
		if line == launchFailedLine && s.readyKnown && !s.finished && !s.ready {
			s.fail(now, "无法创建 Java 进程", emit)
			return
		}
		if !s.useLatest && !s.finished {
			s.line(name, line, now, cfg, history, emit)
		}
	}); gap && !started {
		// If a burst hid the start marker, don't infer a startup outcome.
		s.readyKnown = s.ready
	}
	if s.useLatest && !s.finished {
		if gap := s.latest.read(latest, false, func(line string) { s.line(name, line, now, cfg, history, emit) }); gap && !s.ready {
			s.readyKnown = false
		}
	} else {
		s.latest.read(latest, true, nil)
	}
	if obs.status == processRunning && obs.tpsKnown && !obs.run.written.Before(s.phaseSince) {
		s.ready = true
	}
	// A short launch/stop can fall entirely between two process samples.
	marked := !s.phaseSince.IsZero() && hasStopMarker(dir, runID{written: s.phaseSince})
	s.stopped = s.stopped || obs.stopping || marked
	intentional := s.stopped || obs.cleanStop || (s.cleanStop && !s.fatal && s.startupCause == "")
	if !s.stopped && s.startupCause != "" && !s.ready {
		// Some startup failures log ordinary cleanup before exiting.
		intentional = false
	}
	if !s.finished && s.readyKnown && !s.ready && !intentional && !s.critical {
		switch {
		case obs.status == processDead && now.Sub(s.phaseSince) >= 3*time.Second && !s.timeoutSent && (obs.run.pid == 0 || !obs.run.written.Before(s.phaseSince)):
			s.fail(now, s.startupCause, emit)
		case obs.status == processRunning && !obs.run.written.Before(s.phaseSince) && !s.timeoutSent && now.Sub(s.phaseSince) >= time.Duration(cfg.StartupTimeoutSeconds)*time.Second:
			s.timeoutSent = true
			s.send(now, startSlow, "超过启动时限仍未看到就绪信号；实例可能仍在加载。", emit)
		}
	}
	merged := intentional || s.finished || (s.readyKnown && !s.ready) || s.recentCritical(now)
	if obs.status == processDead && (intentional || s.ready || s.critical || s.timeoutSent) {
		s.finished = true
	}
	return merged
}

func (s *logWatch) recentCritical(now time.Time) bool {
	return !s.criticalAt.IsZero() && now.Sub(s.criticalAt) < time.Minute
}

func (s *logWatch) fail(now time.Time, reason string, emit func(logAlert)) {
	s.finished = true
	if reason == "" {
		reason = "实例在报告就绪前退出"
	}
	s.send(now, startFailed, reason+"；请查看本次启动日志。", emit)
}
