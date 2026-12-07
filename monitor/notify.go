package main

import (
	"bytes"
	"context"
	"crypto/tls"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"mime"
	"mime/quotedprintable"
	"net"
	"net/http"
	"net/mail"
	"net/smtp"
	"strconv"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"
)

const (
	maxConfigBytes      = 64 << 10
	maxPushPlusResponse = 64 << 10
	notifyTimeout       = 15 * time.Second
	pushPlusURL         = "https://www.pushplus.plus/send"
)

type config struct {
	IntervalSeconds       int
	TPSThreshold          float64
	LowSamples            int
	StartupTimeoutSeconds int
	AlertSettings         map[string]map[string]bool
	AuthAlerts            bool
	RepeatedPluginAlerts  map[string]bool
	PushPlus              pushPlusConfig
	SMTP                  smtpConfig
}

const (
	alertCrash        = "crash"
	alertLowTPS       = "low_tps"
	alertStartFailed  = "start_failed"
	alertStartTimeout = "start_timeout"
	alertOOM          = "oom"
	alertSaveFailed   = "save_failed"
	alertWorldCorrupt = "world_corrupt"
	alertAuth         = "auth"
	alertPlugin       = "plugin"
)

var alertNames = map[string]bool{
	alertCrash: true, alertLowTPS: true, alertStartFailed: true, alertStartTimeout: true,
	alertOOM: true, alertSaveFailed: true, alertWorldCorrupt: true, alertAuth: true, alertPlugin: true,
}

func (cfg config) enabled(instance, alert string) bool {
	if settings, ok := cfg.AlertSettings[instance]; ok {
		if enabled, exists := settings[alert]; exists {
			return enabled
		}
	}
	if alert == alertAuth {
		return cfg.AuthAlerts
	}
	if alert == alertPlugin {
		return cfg.RepeatedPluginAlerts[instance]
	}
	return true
}

func readAlertSettings(d *json.Decoder) (map[string]map[string]bool, error) {
	var raw map[string]map[string]bool
	if err := d.Decode(&raw); err != nil {
		return nil, errors.New("监控告警开关格式错误")
	}
	if len(raw) > 256 {
		return nil, errors.New("监控实例数量超过限制")
	}
	for instance, settings := range raw {
		if !instanceName.MatchString(instance) || len(settings) > len(alertNames) {
			return nil, errors.New("监控实例告警开关无效")
		}
		for name := range settings {
			if !alertNames[name] {
				return nil, errors.New("监控告警类型无效")
			}
		}
	}
	return raw, nil
}

type pushPlusConfig struct {
	Token string
	Topic string
}

type smtpConfig struct {
	Host      string
	Port      int
	Mode      string
	Username  string
	Password  string
	Sender    string
	Recipient string
}

func readConfig(r io.Reader) (config, error) {
	data, err := io.ReadAll(io.LimitReader(r, maxConfigBytes+1))
	if err != nil {
		return config{}, errors.New("无法读取监控配置")
	}
	if len(data) > maxConfigBytes {
		return config{}, errors.New("监控配置超过大小限制")
	}
	if !utf8.Valid(data) {
		return config{}, errors.New("监控配置必须为 UTF-8")
	}
	cfg := config{IntervalSeconds: 10, TPSThreshold: 15, LowSamples: 3, StartupTimeoutSeconds: 900, AlertSettings: map[string]map[string]bool{}}
	d := json.NewDecoder(bytes.NewReader(data))
	d.UseNumber()
	if err := readConfigObject(d, "", map[string]any{
		"interval_seconds":        &cfg.IntervalSeconds,
		"tps_threshold":           &cfg.TPSThreshold,
		"low_samples":             &cfg.LowSamples,
		"startup_timeout_seconds": &cfg.StartupTimeoutSeconds,
		"alert_settings":          &cfg.AlertSettings,
		"auth_alerts":             &cfg.AuthAlerts,
		"repeated_plugin_alerts":  &cfg.RepeatedPluginAlerts,
		"pushplus": map[string]any{
			"token": &cfg.PushPlus.Token,
			"topic": &cfg.PushPlus.Topic,
		},
		"smtp": map[string]any{
			"host":      &cfg.SMTP.Host,
			"port":      &cfg.SMTP.Port,
			"mode":      &cfg.SMTP.Mode,
			"username":  &cfg.SMTP.Username,
			"password":  &cfg.SMTP.Password,
			"sender":    &cfg.SMTP.Sender,
			"recipient": &cfg.SMTP.Recipient,
		},
	}); err != nil {
		return config{}, err
	}
	if _, err := d.Token(); err != io.EOF {
		return config{}, errors.New("监控配置必须是单个 JSON 对象")
	}
	if cfg.IntervalSeconds < 5 || cfg.IntervalSeconds > 300 {
		return config{}, errors.New("巡检间隔必须为 5–300 秒")
	}
	if cfg.TPSThreshold <= 0 || cfg.TPSThreshold > 20 {
		return config{}, errors.New("TPS 阈值必须大于 0 且不超过 20")
	}
	if cfg.LowSamples < 1 || cfg.LowSamples > 30 {
		return config{}, errors.New("连续低 TPS 次数必须为 1–30")
	}
	if cfg.StartupTimeoutSeconds < 60 || cfg.StartupTimeoutSeconds > 7200 {
		return config{}, errors.New("启动超时必须为 60–7200 秒")
	}
	if cfg.AlertSettings == nil {
		cfg.AlertSettings = map[string]map[string]bool{}
	}
	for instance, settings := range cfg.AlertSettings {
		if !instanceName.MatchString(instance) || len(settings) > len(alertNames) {
			return config{}, errors.New("监控实例告警开关无效")
		}
		for name := range settings {
			if !alertNames[name] {
				return config{}, errors.New("监控告警类型无效")
			}
		}
	}
	if cfg.PushPlus.Token == "" && cfg.SMTP.Host == "" {
		return config{}, errors.New("至少启用 PushPlus 或 SMTP 中的一种通知方式")
	}
	if cfg.SMTP.Host != "" {
		if err := cfg.SMTP.validate(); err != nil {
			return config{}, err
		}
	}
	return cfg, nil
}

// Read exact schema keys and reject nulls, duplicates and type mismatches. Error
// messages may only name keys from the local schema, never input keys or values.
func readConfigObject(d *json.Decoder, prefix string, fields map[string]any) error {
	if t, err := d.Token(); err != nil || t != json.Delim('{') {
		return errors.New("监控配置格式错误：应为 JSON 对象")
	}
	for d.More() {
		t, err := d.Token()
		key, ok := t.(string)
		if err != nil || !ok {
			return errors.New("监控配置不是有效的 JSON")
		}
		dst, ok := fields[key]
		if !ok {
			return errors.New("监控配置包含未知字段")
		}
		if dst == nil {
			return fmt.Errorf("监控配置字段 %s 重复", prefix+key)
		}
		fields[key] = nil
		if nested, ok := dst.(map[string]any); ok {
			if err := readConfigObject(d, prefix+key+".", nested); err != nil {
				return err
			}
			continue
		}
		if !readConfigValue(d, dst) {
			return fmt.Errorf("监控配置字段 %s 的类型或数值无效", prefix+key)
		}
	}
	if t, err := d.Token(); err != nil || t != json.Delim('}') {
		return errors.New("监控配置不是有效的 JSON")
	}
	return nil
}

func readConfigValue(d *json.Decoder, dst any) bool {
	t, err := d.Token()
	if err != nil {
		return false
	}
	switch p := dst.(type) {
	case *bool:
		v, ok := t.(bool)
		*p = v
		return ok
	case *map[string]map[string]bool:
		if t != json.Delim('{') {
			return false
		}
		raw := make(map[string]map[string]bool)
		for d.More() {
			key, err := d.Token()
			instance, ok := key.(string)
			if err != nil || !ok || !instanceName.MatchString(instance) || raw[instance] != nil || len(raw) >= 256 {
				return false
			}
			open, err := d.Token()
			if err != nil || open != json.Delim('{') {
				return false
			}
			settings := make(map[string]bool)
			for d.More() {
				field, err := d.Token()
				name, ok := field.(string)
				if err != nil || !ok || !alertNames[name] || len(settings) >= len(alertNames) {
					return false
				}
				if _, exists := settings[name]; exists {
					return false
				}
				value, err := d.Token()
				enabled, ok := value.(bool)
				if err != nil || !ok {
					return false
				}
				settings[name] = enabled
			}
			if end, err := d.Token(); err != nil || end != json.Delim('}') {
				return false
			}
			raw[instance] = settings
		}
		if end, err := d.Token(); err != nil || end != json.Delim('}') {
			return false
		}
		*p = raw
		return true
	case *map[string]bool:
		if t != json.Delim('[') {
			return false
		}
		names := make(map[string]bool)
		for d.More() {
			token, err := d.Token()
			name, ok := token.(string)
			if err != nil || !ok || !instanceName.MatchString(name) || names[name] || len(names) >= 256 {
				return false
			}
			names[name] = true
		}
		end, err := d.Token()
		*p = names
		return err == nil && end == json.Delim(']')
	case *string:
		v, ok := t.(string)
		*p = v
		return ok
	case *int:
		if v, ok := t.(json.Number); ok {
			*p, err = strconv.Atoi(string(v))
			return err == nil
		}
	case *float64:
		if v, ok := t.(json.Number); ok {
			*p, err = v.Float64()
			return err == nil
		}
	}
	return false
}

func (cfg smtpConfig) validate() error {
	if !validSMTPHost(cfg.Host) {
		return errors.New("SMTP 主机必须是有效的域名或 IP 地址")
	}
	if cfg.Port < 1 || cfg.Port > 65535 {
		return errors.New("SMTP 端口必须为 1–65535")
	}
	if cfg.Mode != "tls" && cfg.Mode != "starttls" {
		return errors.New("SMTP 加密模式必须为 tls 或 starttls")
	}
	if (cfg.Username == "") != (cfg.Password == "") || strings.IndexByte(cfg.Username, 0) >= 0 || strings.IndexByte(cfg.Password, 0) >= 0 {
		return errors.New("SMTP 用户名和密码必须同时填写或同时留空，且不能含空字符")
	}
	if !validSMTPAddress(cfg.Sender) {
		return errors.New("SMTP 发件人必须是单个有效的邮件地址")
	}
	if !validSMTPAddress(cfg.Recipient) {
		return errors.New("SMTP 收件人必须是单个有效的邮件地址")
	}
	return nil
}

func validSMTPHost(host string) bool {
	if net.ParseIP(host) != nil {
		return true
	}
	host = strings.TrimSuffix(host, ".")
	if len(host) == 0 || len(host) > 253 {
		return false
	}
	for _, label := range strings.Split(host, ".") {
		if len(label) == 0 || len(label) > 63 || label[0] == '-' || label[len(label)-1] == '-' {
			return false
		}
		for _, c := range label {
			if !(c >= 'a' && c <= 'z' || c >= 'A' && c <= 'Z' || c >= '0' && c <= '9' || c == '-') {
				return false
			}
		}
	}
	return true
}

func validSMTPAddress(address string) bool {
	if len(address) > 254 || strings.ContainsAny(address, "<>") {
		return false
	}
	for _, c := range address {
		if c < '!' || c > '~' {
			return false
		}
	}
	parsed, err := mail.ParseAddress(address)
	return err == nil && parsed.Address == address
}

// A nil error means the selected provider accepted the message, not that it was delivered.
func (cfg config) send(ctx context.Context, channel, title, body string) error {
	ctx, cancel := context.WithTimeout(ctx, notifyTimeout)
	defer cancel()
	var err error
	switch channel {
	case "pushplus":
		err = cfg.PushPlus.send(ctx, http.DefaultTransport, title, body)
	case "smtp":
		err = cfg.SMTP.send(ctx, title, body)
	default:
		return errors.New("不支持该通知渠道")
	}
	if err != nil {
		switch ctx.Err() {
		case context.Canceled:
			return errors.New("通知请求已取消")
		case context.DeadlineExceeded:
			return errors.New("通知请求超时")
		}
	}
	return err
}

func (cfg pushPlusConfig) send(ctx context.Context, transport http.RoundTripper, title, body string) error {
	if cfg.Token == "" {
		return errors.New("PushPlus 通知未启用")
	}
	data, err := json.Marshal(struct {
		Token    string `json:"token"`
		Title    string `json:"title"`
		Content  string `json:"content"`
		Topic    string `json:"topic,omitempty"`
		Template string `json:"template"`
	}{cfg.Token, title, body, cfg.Topic, "txt"})
	if err != nil {
		return errors.New("无法编码 PushPlus 通知")
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, pushPlusURL, bytes.NewReader(data))
	if err != nil {
		return errors.New("无法创建 PushPlus 请求")
	}
	req.Header.Set("Content-Type", "application/json")
	client := http.Client{
		Transport: transport,
		CheckRedirect: func(*http.Request, []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}
	resp, err := client.Do(req)
	if err != nil {
		return errors.New("PushPlus 请求失败")
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return errors.New("PushPlus 返回了失败的 HTTP 状态")
	}
	result, err := io.ReadAll(io.LimitReader(resp.Body, maxPushPlusResponse+1))
	var reply struct {
		Code int `json:"code"`
	}
	if err != nil || len(result) > maxPushPlusResponse || json.Unmarshal(result, &reply) != nil {
		return errors.New("PushPlus 响应无效")
	}
	if reply.Code != http.StatusOK {
		return errors.New("PushPlus 未接受通知请求")
	}
	return nil
}

func (cfg smtpConfig) send(ctx context.Context, title, body string) error {
	if cfg.Host == "" {
		return errors.New("SMTP 通知未启用")
	}
	if err := cfg.validate(); err != nil {
		return err
	}
	subject, err := smtpSubject(title)
	if err != nil {
		return err
	}

	dialer := net.Dialer{}
	raw, err := dialer.DialContext(ctx, "tcp", net.JoinHostPort(cfg.Host, strconv.Itoa(cfg.Port)))
	if err != nil {
		return errors.New("无法连接 SMTP 服务器")
	}
	defer raw.Close()
	// Closing the socket interrupts net/smtp commands even on cancellation
	// without a deadline. The deadline bounds the entire SMTP exchange.
	stop := context.AfterFunc(ctx, func() { _ = raw.Close() })
	defer stop()
	if deadline, ok := ctx.Deadline(); ok {
		if err := raw.SetDeadline(deadline); err != nil {
			return errors.New("无法设置 SMTP 连接时限")
		}
	}

	tlsConfig := &tls.Config{ServerName: cfg.Host, MinVersion: tls.VersionTLS12}
	conn := raw
	if cfg.Mode == "tls" {
		secured := tls.Client(raw, tlsConfig)
		if err := secured.HandshakeContext(ctx); err != nil {
			return errors.New("SMTP TLS 连接或证书校验失败")
		}
		conn = secured
	}
	client, err := smtp.NewClient(conn, cfg.Host)
	if err != nil {
		return errors.New("SMTP 服务器问候失败")
	}
	if cfg.Mode == "starttls" {
		if ok, _ := client.Extension("STARTTLS"); !ok {
			return errors.New("SMTP 服务器未提供必需的 STARTTLS")
		}
		if err := client.StartTLS(tlsConfig); err != nil {
			return errors.New("SMTP STARTTLS 连接或证书校验失败")
		}
	}
	if cfg.Username != "" {
		if err := client.Auth(smtp.PlainAuth("", cfg.Username, cfg.Password, cfg.Host)); err != nil {
			return errors.New("SMTP 身份验证失败")
		}
	}
	if err := client.Mail(cfg.Sender); err != nil {
		return errors.New("SMTP 服务器拒绝了发件人")
	}
	if err := client.Rcpt(cfg.Recipient); err != nil {
		return errors.New("SMTP 服务器拒绝了收件人")
	}
	data, err := client.Data()
	if err != nil {
		return errors.New("SMTP 服务器拒绝接收邮件内容")
	}
	if err := cfg.writeMessage(data, subject, body); err != nil {
		return errors.New("无法写入 SMTP 邮件内容")
	}
	if err := data.Close(); err != nil {
		return errors.New("SMTP 服务器未确认接收邮件")
	}
	return nil
}

func smtpSubject(title string) (string, error) {
	if !utf8.ValidString(title) || strings.ContainsFunc(title, unicode.IsControl) {
		return "", errors.New("SMTP 邮件主题含有无效字符")
	}
	subject := mime.BEncoding.Encode("UTF-8", title)
	if subject == title {
		if len("Subject: ")+len(subject) > 998 {
			return "", errors.New("SMTP 邮件主题过长")
		}
	} else {
		subject = strings.ReplaceAll(subject, "?= =?", "?=\r\n =?")
	}
	return subject, nil
}

func (cfg smtpConfig) writeMessage(w io.Writer, subject, body string) error {
	if !utf8.ValidString(body) {
		return errors.New("SMTP 邮件正文必须是有效的 UTF-8")
	}
	if _, err := fmt.Fprintf(w, "From: <%s>\r\nTo: <%s>\r\nSubject: %s\r\n"+
		"MIME-Version: 1.0\r\nContent-Type: text/plain; charset=UTF-8\r\n"+
		"Content-Transfer-Encoding: quoted-printable\r\n\r\n", cfg.Sender, cfg.Recipient, subject); err != nil {
		return err
	}
	encoded := quotedprintable.NewWriter(w)
	if _, err := io.WriteString(encoded, body); err != nil {
		return err
	}
	return encoded.Close()
}
