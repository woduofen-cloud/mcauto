//! mcauto 一键开服 —— Rune 版（替代原来手搓 Win32/GDI 的那个窗口）。
//!
//! 做的还是同一件事：选「离线包 / 在线镜像」→ 跑八步安装与启动 → 最后把面板地址给出来。
//! 真正的活在 Python 侧（`mcauto.launcher`，它按 `stage\tstate\tdetail` 逐行上报），
//! 这个窗口只负责显示，所以两边不会各做一套逻辑、也不会出现"界面说成功、实际没起来"。
//!
//! 线程模型：`AppSpec::setup` 里起一个 worker 线程读子进程 stdout，把结果写进
//! `Arc<Mutex<Shared>>` 后 `waker.wake()`；`AppSpec::poll` 每帧把快照搬进 State，
//! 有变化就返回 true 让视图重绘。视图里没有任何 `unsafe`、没有手写消息循环。
#![forbid(unsafe_code)]

use std::fs::File;
use std::io::{BufRead, BufReader};
use std::path::PathBuf;
use std::process::{Command, Stdio};
use std::sync::{Arc, Mutex};
use std::thread;

use rune::tok::motion;
use rune::{AppSpec, Color, Cx, El, TextStyle, Waker, col, el, row, text};

/// 面板/启动器的配色，和 web 面板（`webui.py`）同一套。
/// 与 mcauto 包版本保持一致（打版本时一起改）。
const VERSION: &str = "1.23.0rc1";
const BG: Color = rgb(0x0B, 0x0D, 0x17);
const CARD: Color = rgb(0x16, 0x1A, 0x2B);
const CARD_ON: Color = rgb(0x1E, 0x1B, 0x3A);
const LINE: Color = rgb(0x2A, 0x2F, 0x45);
const TEXT: Color = rgb(0xEC, 0xEE, 0xF7);
const DIM: Color = rgb(0x8B, 0x92, 0xAD);
const DIM2: Color = rgb(0x5E, 0x66, 0x82);
const PURPLE: Color = rgb(0x8B, 0x5C, 0xF6);
const CYAN: Color = rgb(0x22, 0xD3, 0xEE);
const PINK: Color = rgb(0xF4, 0x72, 0xB6);
const GREEN: Color = rgb(0x34, 0xD3, 0x99);
const RED: Color = rgb(0xF8, 0x71, 0x71);
const AMBER: Color = rgb(0xF5, 0xB0, 0x4B);

const fn rgb(r: u8, g: u8, b: u8) -> Color {
    Color {
        r: r as f32 / 255.0,
        g: g as f32 / 255.0,
        b: b as f32 / 255.0,
        a: 1.0,
    }
}

/// Python 侧上报的八步，顺序即界面顺序。
const STAGES: [(&str, &str); 8] = [
    ("preflight", "检查离线包"),
    ("python", "准备 Python"),
    ("deps", "安装面板依赖"),
    ("core", "安装 mcauto"),
    ("java", "准备 Java"),
    ("panel", "启动面板"),
    ("open", "打开面板"),
    ("trim", "释放内存"),
];

/// 和 `launcher/src/main.rs`（Win32 版）用的同一段引导：包内 CPython 是隔离模式，
/// `-m mcauto.launcher` 找不到当前目录的包，必须把包目录塞进 `sys.path`。
const BOOTSTRAP: &str = "import sys; sys.path.insert(0, sys.argv.pop(1)); import runpy; \
                         runpy.run_module('mcauto.launcher', run_name='__main__')";

#[derive(Clone, Copy, PartialEq, Eq)]
enum Mode {
    Offline,
    Online,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Status {
    Pending,
    Running,
    Ok,
    Skip,
    Fail,
}

#[derive(Clone)]
struct Row {
    state: Status,
    detail: String,
}

#[derive(Clone, Default)]
struct Shared {
    /// 子进程还没吐过任何东西时为 false——poll 靠它区分"没有消息"和"消息是空的"，
    /// 否则首次 poll 会把场景（--scene）预先填好的文案清空。
    touched: bool,
    rows: Vec<Row>,
    status: String,
    finished: Option<bool>,
    /// 界面不需要知道版本，但日志里能看到 `boot:` 行。
    log: Vec<String>,
}

struct State {
    mode: Mode,
    rows: Vec<Row>,
    status: String,
    finished: Option<bool>,
    running: bool,
    port: u16,
    shared: Arc<Mutex<Shared>>,
    waker: Option<Waker>,
}

impl Default for State {
    fn default() -> Self {
        let mode = match std::env::var("MCAUTO_LAUNCH_MODE").unwrap_or_default().as_str() {
            "online" => Mode::Online,
            _ => Mode::Offline,
        };
        let port = std::env::var("MCAUTO_LAUNCH_PORT")
            .ok()
            .and_then(|p| p.parse().ok())
            .unwrap_or(8413);
        Self {
            mode,
            rows: STAGES.iter().map(|_| empty_row()).collect(),
            status: "选一种来源，然后点「开始开服」".into(),
            finished: None,
            running: false,
            port,
            shared: Arc::new(Mutex::new(Shared::default())),
            waker: None,
        }
    }
}

fn empty_row() -> Row {
    Row {
        state: Status::Pending,
        detail: String::new(),
    }
}

// ---------------------------------------------------------------- 后台进程

/// 找 python：环境变量 → 包内自带 → PATH。
fn python(dir: &PathBuf) -> PathBuf {
    if let Ok(p) = std::env::var("MCAUTO_LAUNCH_PY") {
        return PathBuf::from(p);
    }
    let embedded = dir.join("vendor").join("py").join("python.exe");
    if embedded.is_file() {
        return embedded;
    }
    PathBuf::from("python")
}

/// 程序所在目录（面板包根）。Rune 版通常和 `mcauto\`、`vendor\` 同级。
fn app_dir() -> PathBuf {
    if let Ok(dir) = std::env::var("MCAUTO_LAUNCH_DIR") {
        return PathBuf::from(dir);
    }
    std::env::current_exe()
        .ok()
        .and_then(|exe| exe.parent().map(|p| p.to_path_buf()))
        .unwrap_or_else(|| PathBuf::from("."))
}

fn start_worker(state: &mut State, waker: Waker) {
    if state.running {
        return;
    }
    state.running = true;
    state.finished = None;
    let mode = match state.mode {
        Mode::Offline => "offline",
        Mode::Online => "online",
    };
    let port = state.port;
    let shared = Arc::clone(&state.shared);
    {
        let mut guard = shared.lock().unwrap_or_else(|e| e.into_inner());
        guard.touched = false;
        guard.rows = STAGES.iter().map(|_| empty_row()).collect();
        guard.status = "正在开服…".into();
        guard.finished = None;
        guard.log.clear();
    }
    state.rows = STAGES.iter().map(|_| empty_row()).collect();
    state.status = "正在开服…".into();

    thread::spawn(move || {
        let dir = app_dir();
        let tmp = dir.join(".mc-tmp");
        let _ = std::fs::create_dir_all(&tmp);
        let mut cmd = Command::new(python(&dir));
        cmd.arg("-u")
            .arg("-c")
            .arg(BOOTSTRAP)
            .arg(dir.to_string_lossy().to_string())
            .arg("--mode")
            .arg(mode)
            .arg("--port")
            .arg(port.to_string())
            .arg("--format")
            .arg("tsv")
            .current_dir(&dir)
            .env("MCAUTO_VENDOR", dir.join("vendor"))
            .env("PYTHONUTF8", "1")
            .env("PYTHONIOENCODING", "utf-8")
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        // 测试/无人值守时不要弹浏览器（launcher.py 默认会开）。
        if std::env::var_os("MCAUTO_LAUNCH_NOBROWSER").is_some() {
            cmd.arg("--no-browser");
        }
        if tmp.is_dir() {
            cmd.env("TMP", &tmp).env("TEMP", &tmp).env("TMPDIR", &tmp);
        }

        // 落一份纯文本日志：GUI 报错时用户能直接把文件贴出来，不用截图。
        let log_path = tmp.join("launcher.log");
        let mut log_file = File::create(&log_path).ok();
        let mut write_log = |text: &str| {
            use std::io::Write as _;
            if let Some(f) = log_file.as_mut() {
                // 子进程偶尔用 \r 回来刷同一行（进度式输出）。真按 \r 写进文件，
                // 用记事本/PowerShell 打开会把两行粘成一行，所以统一换成换行。
                let text = text.replace('\r', "\n");
                let _ = writeln!(f, "{}", text.trim_end());
                let _ = f.flush();
            }
        };
        write_log(&format!(
            "boot: exe={:?} dir={:?} tmp={:?} port={port}",
            std::env::current_exe().ok(),
            dir,
            tmp
        ));

        let wake_main = waker.clone();
        let mut push = |line: String| {
            write_log(&line);
            let mut guard = shared.lock().unwrap_or_else(|e| e.into_inner());
            guard.touched = true;
            apply_line(&mut guard, &line);
            drop(guard);
            wake_main();
        };

        match cmd.spawn() {
            Ok(mut child) => {
                if let Some(stderr) = child.stderr.take() {
                    let err_log_path = log_path.clone();
                    let shared_err = Arc::clone(&shared);
                    let waker_err = waker.clone();
                    thread::spawn(move || {
                        for line in BufReader::new(stderr).lines().map_while(Result::ok) {
                            if let Ok(mut f) = std::fs::OpenOptions::new()
                                .create(true)
                                .append(true)
                                .open(&err_log_path)
                            {
                                use std::io::Write as _;
                                let _ = writeln!(f, "[stderr] {line}");
                            }
                            let mut guard = shared_err.lock().unwrap_or_else(|e| e.into_inner());
                            guard.log.push(line);
                            drop(guard);
                            waker_err();
                        }
                    });
                }
                if let Some(stdout) = child.stdout.take() {
                    for line in BufReader::new(stdout).lines().map_while(Result::ok) {
                        push(line);
                    }
                }
                let code = child.wait().map(|s| s.success()).unwrap_or(false);
                let mut guard = shared.lock().unwrap_or_else(|e| e.into_inner());
                guard.touched = true;
                if guard.finished.is_none() {
                    guard.finished = Some(code);
                    guard.status = if code {
                        format!("面板已就绪 http://127.0.0.1:{port}/")
                    } else {
                        "开服失败，日志末尾在启动器日志里".to_string()
                    };
                }
                drop(guard);
                waker();
            }
            Err(err) => {
                let mut guard = shared.lock().unwrap_or_else(|e| e.into_inner());
                guard.touched = true;
                guard.finished = Some(false);
                guard.status = format!("起不来 python：{err}（先跑一次 Setup-Offline.cmd）");
                guard
                    .log
                    .push(format!("spawn {:?} failed: {err}", python(&dir)));
                drop(guard);
                waker();
            }
        }
    });
}

/// 把一行 `stage\tstate\tdetail` 并进快照。
fn apply_line(shared: &mut Shared, line: &str) {
    let mut parts = line.split('\t');
    let (Some(id), Some(state)) = (parts.next(), parts.next()) else {
        shared.log.push(line.to_string());
        return;
    };
    let detail = parts.next().unwrap_or("").trim().to_string();
    let status = match state {
        "ok" => Status::Ok,
        "skip" => Status::Skip,
        "fail" | "bad" => Status::Fail,
        "run" | "start" => Status::Running,
        _ => Status::Running,
    };
    if id == "done" {
        shared.finished = Some(status != Status::Fail);
        if !detail.is_empty() {
            shared.status = detail;
        }
        return;
    }
    let Some(index) = STAGES.iter().position(|(key, _)| *key == id) else {
        shared.log.push(line.to_string());
        return;
    };
    let rows = &mut shared.rows;
    if rows.len() < STAGES.len() {
        rows.resize(STAGES.len(), empty_row());
    }
    rows[index] = Row { state: status, detail };
    // 没上报过的、排在当前进度之后的，标成"进行中"。
    let done = rows
        .iter()
        .filter(|r| matches!(r.state, Status::Ok | Status::Skip | Status::Fail))
        .count();
    if done < rows.len() {
        for row in rows.iter_mut().skip(done).take(1) {
            if row.state == Status::Pending {
                row.state = Status::Running;
            }
        }
    }
}

// ---------------------------------------------------------------- 视图

fn card(mode: Mode, current: Mode, title: &'static str, badge: &'static str, desc: &'static str, hint: &'static str, key: &'static str) -> El {
    let on = mode == current;
    let head = row()
        .w_full()
        .gap(8.0)
        .align(rune::Align::Center)
        .child(text(title).font(TextStyle::new(15.0, 600.0)).color(if on { TEXT } else { DIM }))
        .child(el().grow(1.0))
        .child(
            text(if on { "已选" } else { badge })
                .font(TextStyle::new(11.0, 500.0))
                .color(if on { PURPLE } else { DIM2 })
                .padding(0.0),
        );
    col()
        .key(key)
        .grow(1.0)
        .gap(6.0)
        .padding(16.0)
        .radius(12.0)
        .fill(if on { CARD_ON } else { CARD })
        .border(1.0, if on { PURPLE } else { LINE })
        .motion(motion::SNAPPY)
        .on_press(move |s: &mut State| s.mode = mode)
        .child(head)
        .child(text(desc).font(TextStyle::new(12.0, 400.0)).color(DIM))
        .child(text(hint).font(TextStyle::new(11.0, 400.0)).color(DIM2))
}

fn stage_row(index: usize, row_: &Row) -> El {
    let (glyph, color) = match row_.state {
        Status::Pending => ("·", DIM2),
        Status::Running => ("◆", CYAN),
        Status::Ok => ("✓", GREEN),
        Status::Skip => ("–", DIM2),
        Status::Fail => ("✗", RED),
    };
    let name_color = match row_.state {
        Status::Pending | Status::Skip => DIM2,
        Status::Fail => RED,
        _ => TEXT,
    };
    let detail_color = match row_.state {
        Status::Fail => RED,
        Status::Pending => DIM2,
        _ => DIM,
    };
    row()
        .key(format!("stage-{index}"))
        .w_full()
        .h(28.0)
        .gap(10.0)
        .align(rune::Align::Center)
        .child(text(glyph).font(TextStyle::new(13.0, 500.0)).color(color).w(16.0))
        .child(text(STAGES[index].1).font(TextStyle::new(12.5, 500.0)).color(name_color))
        .child(el().grow(1.0))
        .child(
            text(row_.detail.clone())
                .font(TextStyle::new(11.0, 400.0))
                .color(detail_color)
                .max_w(420.0)
                .truncate(),
        )
}

fn view(s: &State, _cx: &mut Cx<State>) -> El {
    let done = s
        .rows
        .iter()
        .filter(|r| matches!(r.state, Status::Ok | Status::Skip | Status::Fail))
        .count();
    let total = STAGES.len().max(1);
    let progress = done as f32 / total as f32;

    let header = row()
        .w_full()
        .padding(22.0)
        .gap(12.0)
        .align(rune::Align::End)
        .child(
            col()
                .gap(2.0)
                .child(text("mcauto").font(TextStyle::new(24.0, 700.0)).color(TEXT))
                .child(text("一键开服").font(TextStyle::new(12.0, 400.0)).color(DIM)),
        )
        .child(el().grow(1.0))
        .child(
        text(format!("v{VERSION}"))
            .font(TextStyle::new(11.0, 400.0))
            .color(DIM2),
    );

    // 角度是 CSS 语义：0 朝上、PI/2 朝右。要横向铺开就必须 PI/2，用 0 只会在一根
    // 4 pt 高的竖条里渐变，看起来像一根纯色线。
    let rule = el()
        .w_full()
        .h(3.0)
        .linear_gradient(1.5708, [(0.0, PURPLE), (0.55, CYAN), (1.0, PINK)]);

    let cards = row()
        .w_full()
        .gap(14.0)
        .child(card(
            Mode::Offline,
            s.mode,
            "离线（用包里的东西）",
            "点我",
            "不联网 · vendor 里的 JDK / jar / 轮子",
            "包里带 vendor 才能用；装完就是完全离线",
            "card-offline",
        ))
        .child(card(
            Mode::Online,
            s.mode,
            "在线（走镜像下最新）",
            "点我",
            "CERNET → 清华 → 南大 → 华为 → 官方兜底",
            "第一次跑要联网，JDK / jar 走国内镜像",
            "card-online",
        ));

    // 运行中也不改文案：状态行已经在说"正在开服…"，按钮再重复一遍反而更乱。
    let button_label = "开始开服";
    let action = el()
        .key("go")
        .size(132.0, 34.0)
        .radius(8.0)
        .fill(if s.running { CARD } else { PURPLE })
        .border(1.0, if s.running { LINE } else { PURPLE })
        .align(rune::Align::Center)
        .child(
            text(button_label)
                .font(TextStyle::new(13.0, 600.0))
                .color(if s.running { DIM2 } else { Color::WHITE }),
        )
        .on_press(|s: &mut State| {
            if let Some(waker) = s.waker.clone() {
                start_worker(s, waker);
            }
        });

    let chrome = row()
        .key("close")
        .size(84.0, 34.0)
        .radius(8.0)
        .fill(CARD)
        .border(1.0, LINE)
        .align(rune::Align::Center)
        .child(text("关闭").font(TextStyle::new(12.0, 500.0)).color(DIM))
        .on_press(|_s: &mut State| std::process::exit(0));

    let footer = row()
        .key("footer")
        .w_full()
        .h(44.0)
        .gap(12.0)
        .align(rune::Align::Center)
        .child(
            text(s.status.clone())
                .font(TextStyle::new(12.0, 500.0))
                .color(match s.finished {
                    Some(true) => GREEN,
                    Some(false) => RED,
                    None if s.running => CYAN,
                    None => DIM,
                }),
        )
        .child(el().grow(1.0))
        .child(chrome)
        .child(action);

    // 进度条：底槽 + 按比例伸长的渐变条（两层元素，不用手写绘制）。
    let bar = el()
        .key("progress")
        .w_full()
        .h(6.0)
        .radius(3.0)
        .fill(LINE)
        .child(
            el()
                .w_frac(progress)
                .h(6.0)
                .radius(3.0)
                .linear_gradient(1.5708, [(0.0, PURPLE), (0.6, CYAN), (1.0, PINK)]),
        );

    let stages: El = s
        .rows
        .iter()
        .enumerate()
        .fold(col().w_full().gap(2.0), |acc, (i, r)| acc.child(stage_row(i, r)));


    col()
        .w_full()
        .h_full()
        .fill(BG)
        .child(header)
        .child(rule)
        .child(
            col()
                .w_full()
                .grow(1.0)
                .padding(22.0)
                .gap(16.0)
                .child(cards)
                .child(stages)
                .child(el().grow(1.0))
                .child(bar)
                .child(footer),
        )
}

// ---------------------------------------------------------------- 入口

fn main() {
    let spec = AppSpec::<State> {
        setup: Some(|s: &mut State, waker: Waker| {
            s.waker = Some(waker.clone());
            if std::env::var("MCAUTO_LAUNCH_MODE").is_ok() {
                start_worker(s, waker);
            }
        }),
        poll: Some(|s: &mut State, _t: f64, _tx: &mut rune::Tx| -> bool {
            let snapshot = {
                let guard = s.shared.lock().unwrap_or_else(|e| e.into_inner());
                guard.clone()
            };
            if !snapshot.touched {
                return false;
            }
            if snapshot.finished.is_some() && std::env::var_os("MCAUTO_LAUNCH_EXIT_AFTER").is_some() {
        std::process::exit(if snapshot.finished == Some(true) { 0 } else { 1 });
    }
    let changed = snapshot.status != s.status
                || snapshot.finished != s.finished
                || !same_rows(&snapshot.rows, &s.rows);
            if changed {
                s.status = snapshot.status;
                s.finished = snapshot.finished;
                if !snapshot.rows.is_empty() {
                    s.rows = snapshot.rows;
                }
                if s.finished.is_some() {
                    s.running = false;
                }
            }
            changed
        }),
        scenes: &[
            ("online", |s| s.mode = Mode::Online),
            ("busy", |s| {
                s.mode = Mode::Offline;
                s.running = true;
                s.status = "正在开服…".into();
                for (i, row) in s.rows.iter_mut().enumerate() {
                    row.state = match i {
                        0 => Status::Ok,
                        1 => Status::Ok,
                        2 => Status::Running,
                        _ => Status::Pending,
                    };
                    row.detail = match i {
                        0 => "vendor · jar 3 · 轮子 28 · JDK 1".into(),
                        1 => "3.12.10（包内自带）python.exe".into(),
                        2 => "正在装 fastapi / uvicorn…".into(),
                        _ => String::new(),
                    };
                }
            }),
            ("done", |s| {
                s.mode = Mode::Offline;
                s.status = "面板已就绪 http://127.0.0.1:8413/".into();
                s.finished = Some(true);
                [
                    "vendor · jar 3 · 轮子 28 · JDK 1",
                    "3.12.10（包内自带）python.exe",
                    "用包里的轮子装好了，全程没联网",
                    // 版本号与上面的 const VERSION 同步（grep 一起改）
        "已经是 1.21.0，跳过",
                    "Java 21 · jdk-21.0.13.1+2",
                    "http://127.0.0.1:8413/ 已就绪",
                    "已用默认浏览器打开",
                    "启动器本身只占 12 MB，工作集已还给系统",
                ]
                .iter()
                .zip(s.rows.iter_mut())
                .for_each(|(detail, row)| {
                    row.state = Status::Ok;
                    row.detail = (*detail).to_string();
                });
            }),
            ("fail", |s| {
                s.mode = Mode::Offline;
                s.status = "开服失败：Too small maximum heap".into();
                s.finished = Some(false);
                for (i, row) in s.rows.iter_mut().enumerate() {
                    match i {
                        0 => {
                            row.state = Status::Ok;
                            row.detail = "vendor · jar 3 · 轮子 28 · JDK 1".into();
                        }
                        1 => {
                            row.state = Status::Ok;
                            row.detail = "3.12.10（包内自带）python.exe".into();
                        }
                        2 => {
                            row.state = Status::Ok;
                            row.detail = "用包里的轮子装好了，全程没联网".into();
                        }
                        3 => {
                            row.state = Status::Fail;
                            row.detail = "启动前就拦下了：堆内存 1M 只有 1 MB".into();
                        }
                        _ => {}
                    }
                }
            }),
        ],
        ..AppSpec::new("mcauto · 一键开服", (880.0, 660.0), State::default, view)
    };
    rune::App::new(spec).run();
}

fn same_rows(a: &[Row], b: &[Row]) -> bool {
    a.len() == b.len()
        && a.iter().zip(b.iter()).all(|(x, y)| {
            x.state == y.state && x.detail == y.detail
        })
}
