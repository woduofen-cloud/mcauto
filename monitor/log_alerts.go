package main

import (
	"regexp"
	"strings"
	"sync"
	"time"
)

type alertKind string

const (
	startFailed       alertKind = "启动失败"
	startSlow         alertKind = "启动超时"
	outOfMemory       alertKind = "JVM 内存耗尽"
	saveFailed        alertKind = "存档写入失败"
	worldCorrupt      alertKind = "主存档损坏或无法读取"
	authUnavailable   alertKind = "Mojang 鉴权持续不可用"
	pluginError       alertKind = "插件 / Mod 异常"
	logUnexpectedExit alertKind = "服务端意外退出"
)

const (
	alertCooldown   = 10 * time.Minute
	repeatWindow    = 5 * time.Minute
	repeatSpan      = 30 * time.Second
	maxPluginGroups = 30
)

type logAlert struct {
	kind   alertKind
	detail string
}

func alertKey(kind alertKind) string {
	switch kind {
	case logUnexpectedExit:
		return alertCrash
	case startFailed:
		return alertStartFailed
	case startSlow:
		return alertStartTimeout
	case outOfMemory:
		return alertOOM
	case saveFailed:
		return alertSaveFailed
	case worldCorrupt:
		return alertWorldCorrupt
	case authUnavailable:
		return alertAuth
	case pluginError:
		return alertPlugin
	default:
		return string(kind)
	}
}

type pluginIncident struct {
	Instance  string    `json:"instance"`
	Component string    `json:"component"`
	Reason    string    `json:"reason"`
	Count     int       `json:"count"`
	At        time.Time `json:"at"`
}

type incidents struct {
	mu   sync.Mutex
	rows []pluginIncident
}

func (s *incidents) record(name, component, reason string, now time.Time) {
	s.mu.Lock()
	defer s.mu.Unlock()
	count := 1
	for i, row := range s.rows {
		if row.Instance == name && row.Component == component && row.Reason == reason {
			count += row.Count
			copy(s.rows[i:], s.rows[i+1:])
			s.rows = s.rows[:len(s.rows)-1]
			break
		}
	}
	if len(s.rows) == maxPluginGroups {
		copy(s.rows, s.rows[1:])
		s.rows = s.rows[:maxPluginGroups-1]
	}
	s.rows = append(s.rows, pluginIncident{name, component, reason, count, now})
}

func (s *incidents) recent() []pluginIncident {
	s.mu.Lock()
	defer s.mu.Unlock()
	rows := make([]pluginIncident, len(s.rows))
	for i, row := range s.rows {
		rows[len(rows)-1-i] = row
	}
	return rows
}

var (
	readyLog      = regexp.MustCompile(`^Done \([0-9.]+s\)!`)
	logHeader     = regexp.MustCompile(`^(?:\[[^\]\r\n]{1,28}\] )?(?:\[[^\]\r\n]*/(INFO|WARN|ERROR|FATAL)\]|\[(INFO|WARN|ERROR|FATAL)\])(?: \[[^\]\r\n]*\])?: `)
	componentName = `[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,63}`
	pluginEnable  = regexp.MustCompile(`^Error occurred while enabling (` + componentName + `)(?: |$)`)
	pluginEvent   = regexp.MustCompile(`^Could not pass event [a-zA-Z0-9_.$]+ to (` + componentName + `)(?: |$)`)
	pluginLoad    = regexp.MustCompile(`^Could not load plugin ['"]?(` + componentName + `)(?:['" :]|$)`)
	modRuntime    = regexp.MustCompile(`^(?:Exception caught during firing event|Caught exception) (?:from|for) mod(?:id)? ['"]?(` + componentName + `)(?:['" :]|$)`)
	javaOOM       = regexp.MustCompile(`^(?:Exception in thread "[^"\r\n]+" |Caused by: )?java\.lang\.OutOfMemoryError(?::|$)`)
)

func logMessage(line string) (level, message string) {
	m := logHeader.FindStringSubmatchIndex(line)
	if m == nil {
		return "", line
	}
	i := 2
	if m[i] < 0 {
		i = 4
	}
	return line[m[i]:m[i+1]], line[m[1]:]
}

func startupReason(line string) string {
	line = strings.ToLower(line)
	for _, rule := range [...]struct{ part, reason string }{
		{"failed to bind to port", "端口绑定失败"},
		{"unsupportedclassversionerror", "Java 版本不兼容"},
		{"you need to agree to the eula", "尚未同意 EULA"},
		{"invalid or corrupt jarfile", "服务端 JAR 无法读取"},
		{"incompatible mod set", "Mod 依赖或版本不兼容"},
		{"mod resolution failed", "Mod 依赖解析失败"},
		{"missing or unsupported mandatory dependencies", "Mod 依赖缺失或不兼容"},
		{"duplicate mod", "存在重复 Mod"},
		{"mixin apply failed", "Mixin 加载失败"},
		{"failed to load datapack", "数据包加载失败"},
	} {
		if strings.Contains(line, rule.part) {
			return rule.reason
		}
	}
	return ""
}

type repeats struct {
	first, last time.Time
	count       int
	sent        time.Time
}

func (r *repeats) add(now time.Time) bool {
	if r.first.IsZero() || now.Sub(r.first) > repeatWindow {
		r.first, r.count = now, 0
	}
	r.last = now
	r.count++
	return r.count >= 3 && now.Sub(r.first) >= repeatSpan
}

type logWatch struct {
	console, latest                                               logCursor
	phaseSince                                                    time.Time
	ready, readyKnown, finished, critical, timeoutSent, useLatest bool
	criticalAt                                                    time.Time
	cleanStop, stopped                                            bool
	fatal                                                         bool
	startupCause                                                  string
	auth                                                          repeats
	plugins                                                       map[[2]string]repeats
	lastSent                                                      map[alertKind]time.Time
}

func (s *logWatch) start(when time.Time, foreground bool) {
	s.phaseSince = when
	s.ready, s.finished, s.critical, s.timeoutSent = false, false, false, false
	s.readyKnown, s.useLatest = true, foreground
	s.cleanStop, s.stopped = false, false
	s.fatal = false
	s.criticalAt = time.Time{}
	s.startupCause = ""
	s.auth = repeats{}
	clear(s.plugins)
}

func (s *logWatch) send(now time.Time, kind alertKind, detail string, emit func(logAlert)) {
	if last := s.lastSent[kind]; !last.IsZero() && now.Sub(last) < alertCooldown {
		return
	}
	if s.lastSent == nil {
		s.lastSent = make(map[alertKind]time.Time)
	}
	s.lastSent[kind] = now
	emit(logAlert{kind, detail})
}

func hasReadyLine(text string) bool {
	for _, line := range strings.Split(text, "\n") {
		level, message := logMessage(strings.TrimSpace(line))
		if level == "INFO" && readyLog.MatchString(message) {
			return true
		}
	}
	return false
}

func authFailure(message string) bool {
	lower := strings.ToLower(message)
	return strings.Contains(message, "AuthenticationUnavailableException") || strings.HasPrefix(lower, "authentication servers are down") || strings.HasPrefix(lower, "couldn't verify username because servers are unavailable") || strings.HasPrefix(lower, "couldn't verify username because servers are down")
}

// Vanilla and common loaders print local HH:MM:SS. Reconstruct the closest
// non-future date so a batch of errors does not all count at scan time.
var logClock = regexp.MustCompile(`^\[([0-9]{2}:[0-9]{2}:[0-9]{2})\] `)

func eventTime(line string, now time.Time) time.Time {
	if m := logClock.FindStringSubmatch(line); m != nil {
		if clock, err := time.Parse("15:04:05", m[1]); err == nil {
			year, month, day := now.Date()
			at := time.Date(year, month, day, clock.Hour(), clock.Minute(), clock.Second(), 0, now.Location())
			if at.After(now.Add(time.Second)) {
				at = at.AddDate(0, 0, -1)
			}
			return at
		}
	}
	return now
}

func recentRepeatTime(line string, now time.Time) (time.Time, bool) {
	at := eventTime(line, now)
	return at, now.Sub(at) <= repeatWindow
}

func (s *logWatch) line(name, line string, now time.Time, cfg config, history *incidents, emit func(logAlert)) {
	level, message := logMessage(line)
	if level == "INFO" && readyLog.MatchString(message) {
		s.ready, s.readyKnown = true, true
		return
	}
	if shutdownLine.MatchString(line) {
		s.cleanStop = true
	}
	if strings.HasPrefix(message, "<") || strings.HasPrefix(message, "[Not Secure]") {
		return
	}
	if fatalLine.MatchString(line) {
		s.fatal = true
	}
	bad := level == "ERROR" || level == "FATAL"
	lower := strings.ToLower(message)
	if !s.ready && s.readyKnown && s.startupCause == "" {
		s.startupCause = startupReason(message)
	}
	switch {
	case javaOOM.MatchString(message) && (bad || level == ""), bad && strings.Contains(message, ": java.lang.OutOfMemoryError"):
		s.critical = true
		s.criticalAt = now
		s.send(now, outOfMemory, "日志报告 Java 内存耗尽；请检查 JVM 和宿主机内存。", emit)
	case (bad || level == "WARN") && (strings.HasPrefix(lower, "failed to save chunk") || strings.HasPrefix(lower, "failed to save entity") || strings.HasPrefix(lower, "failed to save world")):
		s.critical = true
		s.criticalAt = now
		s.send(now, saveFailed, "服务端报告写入存档失败；请检查可用空间、权限和磁盘状态。", emit)
	case (bad || level == "WARN") && strings.Contains(lower, "level.dat") && !strings.Contains(lower, "level.dat_old") && (strings.Contains(lower, "corrupt") || strings.HasPrefix(lower, "failed to read") || strings.HasPrefix(lower, "failed to load")):
		s.critical = true
		s.criticalAt = now
		s.send(now, worldCorrupt, "服务端报告主存档 level.dat 损坏或读取失败；请检查存档及备份。", emit)
	case s.ready && (bad || level == "WARN") && authFailure(message):
		if at, recent := recentRepeatTime(line, now); recent && s.auth.add(at) {
			s.send(now, authUnavailable, "服务端多次报告会话鉴权不可用；请检查服务器到 Mojang 的连接。", emit)
		}
	}
	if !bad && level != "WARN" {
		return
	}
	for _, rule := range [...]struct {
		re     *regexp.Regexp
		reason string
	}{
		{pluginEnable, "启用失败"}, {pluginLoad, "加载失败"}, {pluginEvent, "事件处理失败"}, {modRuntime, "运行异常"},
	} {
		m := rule.re.FindStringSubmatch(message)
		if m == nil {
			continue
		}
		component := m[1]
		if addressInName.MatchString(component) {
			component = "（已隐藏）"
		}
		at, recent := recentRepeatTime(line, now)
		history.record(name, component, rule.reason, at)
		if recent && (s.ready || !s.readyKnown) {
			if s.plugins == nil {
				s.plugins = make(map[[2]string]repeats)
			}
			for key, r := range s.plugins {
				if now.Sub(r.last) > alertCooldown {
					delete(s.plugins, key)
				}
			}
			key := [2]string{m[1], rule.reason}
			r, known := s.plugins[key]
			if known || len(s.plugins) < maxPluginGroups {
				if r.add(at) && (r.sent.IsZero() || now.Sub(r.sent) >= alertCooldown) {
					r.sent = now
					emit(logAlert{pluginError, "同一插件或 Mod 多次异常；请在监控面板查看。"})
				}
				s.plugins[key] = r
			}
		}
		break
	}
}
