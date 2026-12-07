package main

import (
	"context"
	"crypto/rand"
	"crypto/subtle"
	"encoding/base64"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"syscall"
	"time"
)

// Release builds set version from mcauto.__version__ with go build -ldflags.
var version = "dev"

type result struct {
	OK     bool   `json:"ok"`
	Detail string `json:"detail"`
}

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	if code := command(ctx, os.Args[1:], os.Stdin, os.Stdout, os.Stderr); code != 0 {
		stop()
		os.Exit(code)
	}
}

func command(ctx context.Context, args []string, stdin io.Reader, stdout, stderr io.Writer) int {
	const usage = "用法：mcauto-monitor --version | run --home <数据目录> | validate | test --channel pushplus|smtp"
	if len(args) == 0 {
		fmt.Fprintln(stderr, usage)
		return 2
	}
	flags := flag.NewFlagSet(args[0], flag.ContinueOnError)
	flags.SetOutput(io.Discard) // Never echo arbitrary arguments.
	switch args[0] {
	case "--version":
		if len(args) != 1 {
			fmt.Fprintln(stderr, usage)
			return 2
		}
		fmt.Fprintln(stdout, "mcauto-monitor", version)
		return 0
	case "validate", "test":
		isTest := args[0] == "test"
		var channel string
		if isTest {
			flags.StringVar(&channel, "channel", "", "")
		}
		res := result{Detail: "监控配置有效"}
		if err := flags.Parse(args[1:]); err != nil || flags.NArg() != 0 {
			res.Detail = "监控命令参数无效"
		} else if isTest && channel != "pushplus" && channel != "smtp" {
			res.Detail = "请选择 PushPlus 或邮件渠道"
		} else if cfg, err := readConfig(stdin); err != nil {
			res.Detail = err.Error() // Provider errors are user-facing and sanitized.
		} else if isTest {
			sendCtx, cancel := context.WithTimeout(ctx, 12*time.Second)
			err := cfg.send(sendCtx, channel, "Minecraft 监控测试", "这是一条监控测试通知。")
			cancel()
			if err != nil {
				res.Detail = err.Error()
			} else {
				res = result{true, "通知渠道已接受测试通知，请检查接收端"}
			}
		} else {
			res.OK = true
		}
		if err := json.NewEncoder(stdout).Encode(res); err != nil || !res.OK {
			return 1
		}
		return 0
	case "run":
		home := flags.String("home", "", "")
		if err := flags.Parse(args[1:]); err != nil || flags.NArg() != 0 || !filepath.IsAbs(*home) {
			fmt.Fprintln(stderr, "请通过 --home 指定绝对数据目录")
			return 2
		}
		logger := log.New(stderr, "", log.LstdFlags)
		if err := run(ctx, filepath.Clean(*home), logger); err != nil {
			logger.Print(err)
			return 1
		}
		return 0
	case "-h", "--help", "help":
		fmt.Fprintln(stdout, usage)
		return 0
	default:
		fmt.Fprintln(stderr, usage)
		return 2
	}
}

type controlInfo struct {
	Port  int    `json:"port"`
	Token string `json:"token"`
	PID   int    `json:"pid"`
}

func controlHandler(info controlInfo, stop context.CancelFunc, history *incidents) http.Handler {
	authorization := []byte("Bearer " + info.Token)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if subtle.ConstantTimeCompare([]byte(r.Header.Get("Authorization")), authorization) != 1 {
			http.Error(w, "未授权", http.StatusUnauthorized)
			return
		}
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("Content-Type", "application/json; charset=utf-8")
		switch r.URL.Path {
		case "/status":
			if r.Method != http.MethodGet {
				w.Header().Set("Allow", http.MethodGet)
				w.WriteHeader(http.StatusMethodNotAllowed)
				return
			}
			_ = json.NewEncoder(w).Encode(struct {
				Running   bool             `json:"running"`
				PID       int              `json:"pid"`
				Incidents []pluginIncident `json:"plugin_incidents"`
			}{true, info.PID, history.recent()})
		case "/stop":
			if r.Method != http.MethodPost {
				w.Header().Set("Allow", http.MethodPost)
				w.WriteHeader(http.StatusMethodNotAllowed)
				return
			}
			_, _ = io.WriteString(w, "{}\n")
			// http.Server.Shutdown lets this handler finish flushing the reply.
			stop()
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	})
}

func publishControl(dir string, info controlInfo) error {
	f, err := createControlTemp(dir)
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	defer f.Close()
	if err := json.NewEncoder(f).Encode(info); err != nil {
		return err
	}
	if err := f.Sync(); err != nil {
		return err
	}
	if err := f.Close(); err != nil {
		return err
	}
	return os.Rename(f.Name(), filepath.Join(dir, "control.json"))
}

func loadRunConfig(dir string) (config, error) {
	f, err := openRegular(filepath.Join(dir, "config.json"))
	if err != nil {
		return config{}, errors.New("无法读取监控配置文件")
	}
	defer f.Close()
	return readConfig(f)
}

func run(parent context.Context, home string, logger *log.Logger) (err error) {
	dir := filepath.Join(home, "monitor")
	if err := os.MkdirAll(dir, 0700); err != nil {
		return errors.New("无法创建监控目录")
	}
	if err := checkControlDir(dir); err != nil {
		return err
	}
	lock, err := acquireSingleton(filepath.Join(dir, "run.lock"))
	if err != nil {
		return errors.New("无法独占监控运行锁，请确认没有其他监控进程正在运行")
	}
	defer lock.Close()
	cfg, err := loadRunConfig(dir)
	if err != nil {
		return err
	}
	var secret [32]byte
	if _, err := rand.Read(secret[:]); err != nil {
		return errors.New("无法生成本地监控控制凭据")
	}
	listener, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		return errors.New("无法开启本地监控控制端口")
	}
	defer listener.Close()
	info := controlInfo{listener.Addr().(*net.TCPAddr).Port, base64.RawURLEncoding.EncodeToString(secret[:]), os.Getpid()}
	if err := publishControl(dir, info); err != nil {
		return errors.New("无法发布本地监控控制文件")
	}
	defer func() {
		if removeErr := os.Remove(filepath.Join(dir, "control.json")); removeErr != nil && !errors.Is(removeErr, os.ErrNotExist) {
			err = errors.Join(err, errors.New("无法删除已停止的监控控制文件"))
		}
	}()

	ctx, cancel := context.WithCancel(parent)
	defer cancel()
	history := &incidents{}
	server := &http.Server{
		Handler:           controlHandler(info, cancel, history),
		ReadHeaderTimeout: 2 * time.Second, ReadTimeout: 3 * time.Second,
		WriteTimeout: 3 * time.Second, IdleTimeout: 3 * time.Second, MaxHeaderBytes: 4096,
		ErrorLog: log.New(io.Discard, "", 0),
	}
	serverDone := make(chan error, 1)
	go func() { serverDone <- server.Serve(listener) }()
	observerDone := make(chan struct{})
	observer := observer{home: home, cfg: cfg, logger: logger, history: history}
	go func() {
		defer close(observerDone)
		observer.run(ctx)
	}()
	select {
	case <-ctx.Done():
		shutdownCtx, end := context.WithTimeout(context.Background(), 4*time.Second)
		if server.Shutdown(shutdownCtx) != nil {
			_ = server.Close()
		}
		end()
		<-serverDone
	case <-serverDone:
		cancel()
		_ = server.Close()
		err = errors.New("本地监控控制服务异常退出")
	}
	<-observerDone
	return err
}
