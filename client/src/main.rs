//! mcauto 的原生客户端：左边服务器列表，右边控制台。
//!
//! 界面走 Rune 官方示例那套语言（`tok::theme` 的系统配色 + `type_` 的字号层级 +
//! 4/8/12 的间距刻度 + 6-10 圆角 + 1px 半透明描边），不自己发明颜色，所以明暗两套
//! 主题都是"系统感"的，而不是某个手调出来的紫。
//!
//! 数据全部来自本地面板的 HTTP API（`http://127.0.0.1:8413`）：
//! `GET /api/instances`、`GET /api/instances/{name}`、`GET /api/instances/{name}/logs?tail=N`、
//! `GET /api/system`，以及 `POST .../{start,stop,restart}`。
//!
//! 两个坑写在这里免得再踩：
//! 1. `--snap` / `--frames` 这类无头模式不会建窗，也不能靠真实轮询——那会把握手拖成
//!    "数据还在路上"的空白图。所以无头时用 `scene` 直接灌假数据，只有真正跑窗口时才起
//!    轮询线程。
//! 2. 无头渲染里 `Waker` 不会被调用，轮询线程必须能安静地失败（服务没开也是这样），
//!    否则一次 `--snap` 会把 stderr 刷满。

#![deny(unsafe_code)]


// 配色与尺寸的单一来源：仓库根目录的 shared/theme.json。
mod theme_gen;

use std::collections::HashMap;
use std::io::{Read, Write};
use std::net::TcpStream;
use std::sync::{Arc, Mutex};

/// 第一帧画出来了没有。图形栈在这台机器上起不来时（典型场景：远程桌面、
/// 显卡驱动缺失、Server Core），窗口会停在"黑屏 + 无响应"，既不给日志也不给退路。
/// 这个旗标配合看门狗，把那种情况变成一句人话。
static RENDERED: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);
use std::thread;
use std::time::{Duration, Instant};

use rune::tok::{self, type_};
use rune::{App, AppSpec, CloseResponse, Color, Cx, El, Shadow, TextStyle, TextEdit, Tx, Waker, col, el, row, spacer, text, text_input};
use serde_json::Value;

// ---------------------------------------------------------------- 常量

const API: &str = "http://127.0.0.1:8413";
const POLL_LIST: Duration = Duration::from_secs(2);
const POLL_LOGS: Duration = Duration::from_secs(2);
const TAIL_LINES: usize = 400;
const POLL_PAGES: Duration = Duration::from_millis(1500);
const SHOWN_LINES: usize = 34;

/// 侧栏宽度、顶栏高度这些"手感数字"集中放一处，免得散落。
const VERSION: &str = env!("MCAUTO_VERSION");

const SIDEBAR_W: f32 = 236.0;
const RAIL_W: f32 = 134.0;
/// 折叠后只剩这么宽的一条（玻璃边）。
const RAIL_STRIP: f32 = 22.0;

const TOPBAR_H: f32 = 56.0;
const TABS_H: f32 = 38.0;
const ROW_H: f32 = 44.0;

const TABS: [(&str, &str); 16] = [
    ("home", "首页"),
    ("console", "控制台"),
    ("pack", "整合包"),
    ("worlds", "地图"),
    ("players", "玩家"),
    ("plugins", "插件"),
    ("tunnel", "公网"),
    ("doctor", "体检"),
    ("tools", "工具"),
    ("host", "托管"),
    ("settings", "设置"),
    ("discover", "发现"),
    ("tasks", "任务"),
    ("info", "信息"),
    ("monitor", "监控"),
    ("palette", "配色"),
];

// ---------------------------------------------------------------- 数据

#[derive(Clone, Default)]
struct Server {
    name: String,
    loaders: String,
    minecraft: String,
    memory: String,
    port: u16,
    running: bool,
    pid: Option<u32>,
}

#[derive(Clone, Default)]
struct System {
    cpu_percent: Option<f64>,
    cpu_count: u32,
    mem_used_mb: f64,
    mem_total_mb: f64,
    disk_free_gb: f64,
    disk_total_gb: f64,
    host: String,
}

#[derive(Clone, Default)]
struct Shared {
    servers: Vec<Server>,
    logs: Vec<String>,
    system: System,
    /// 上一次拉取的错误（面板没起来时显示一句人话，而不是空白）
    error: Option<String>,
    /// 递增的东西：轮询线程每次灌新数据就 +1，界面对比它判断"要不要重画"
    stamp: u64,
    /// 待执行的按钮动作，由界面写入、后台线程取走
    pending: Option<(String, Action)>,
    /// 通用命令队列：（路径, JSON 请求体, 说明）。"全部停止 / 恢复 / 卸载 / 跑分"都走这里。
    command: Option<(String, String, String)>,
    /// 点过"全部停止"之后为 true —— 顶部按钮换成"恢复"
    stopped_all: bool,
    /// 动作结果（成功/失败一句话）
    notice: Option<String>,
    /// 一键开服的实时状态（合并进同一个 exe 之后，客户端自己拉起 Python 流程）
    launch: Launch,
    /// 当前页签要用到的 JSON（键见 tab_fetches 的第一列）。
    /// 界面只读快照，所以这里也得跟着 stamp 一起复制。
    pages: HashMap<String, Value>,
}

/// 一键开服的进度。客户端第一次启动、或者面板连不上时，会自己把
/// `python -m mcauto.launcher --format tsv` 拉起来，把八个阶段画在窗口里。
#[derive(Clone)]
struct Launch {
    /// 要不要显示这个覆盖层
    open: bool,
    /// 正在跑
    busy: bool,
    /// 用户点了"离线/在线"之后写这里，后台线程取走
    requested: Option<String>,
    /// 已跑完的阶段：(id, 状态, 详情)
    stages: Vec<(String, String, String)>,
    /// 底部一句话
    status: String,
    /// 面板地址（成功后填）
    url: String,
    /// 失败了吗（决定边框颜色）
    failed: bool,
    /// 自动开服只试一次，免得连不上面板时反复重启流程
    tried: bool,
    /// 开服完成后打开哪个界面：0 窗口（Rune）/ 1 网页（H5）/ 2 终端（TUI）。
    mode: u8,
}

impl Default for Launch {
    fn default() -> Self {
        // open = true：**每次打开软件都先问"用哪种方式运行"**，不替用户做决定。
        Self {
            open: true,
            busy: false,
            requested: None,
            stages: Vec::new(),
            status: "先选择运行方式，再开始部署".into(),
            url: String::new(),
            failed: false,
            tried: false,
            mode: 0,
        }
    }
}

/// 和 `mcauto/launcher.py::STAGES` 一一对应，顺序也一样。
const LAUNCH_STAGES: [(&str, &str); 8] = [
    ("preflight", "检查离线包"),
    ("python", "准备 Python"),
    ("deps", "安装面板依赖"),
    ("core", "安装 mcauto"),
    ("java", "准备 Java"),
    ("panel", "启动面板"),
    ("open", "打开面板"),
    ("trim", "释放内存"),
];

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Action {
    Start,
    Stop,
    Restart,
}

impl Action {
    fn path(self) -> &'static str {
        match self {
            Action::Start => "start",
            Action::Stop => "stop",
            Action::Restart => "restart",
        }
    }
    fn verb(self) -> &'static str {
        match self {
            Action::Start => "启动",
            Action::Stop => "停止",
            Action::Restart => "重启",
        }
    }
}

struct State {
    shared: Arc<Mutex<Shared>>,
    /// 轮询线程按它决定"日志要看哪个服务器"；界面上换选中项时同步写它。
    cursor: Arc<Mutex<usize>>,
    /// 页签轮询线程看这个：(页签下标, 实例下标)。换页签/换实例都会写一次，
    /// 后台看到变化就立刻重拉，而不是干等下一个 1.5 秒。
    focus: Arc<Mutex<(usize, usize)>>,
    /// 鼠标正悬停在刻度栏第几项（液体金属的放大/提亮都看它）
    hover_rail: Option<usize>,
    /// 侧边栏是否展开：默认只留一条 10pt 的边，鼠标压上去才整块滑出来
    side_open: bool,
    /// 右侧刻度栏是否展开（默认折叠，鼠标移上去自动展开）。
    rail_open: bool,
    /// 覆盖层里选的是"在线"还是"离线"
    launch_online: bool,
    selected: usize,
    tab: usize,
    seen_stamp: u64,
    seen_selected: usize,
    seen_tab: usize,
    static_mode: bool,
    /// 「数据目录」卡里那个手填路径的输入框。放 State 而不是快照里，
    /// 是因为 TextEdit 要能被 on_edit 原地改，而快照每 1.5 秒就被整个换掉。
    dd_path: TextEdit,
    balloon_confirm: bool,
}


// ---------------------------------------------------------------- 页签数据

/// 每个页签要拉哪些 JSON：(键, 路径模板)。`{name}` 会被换成实例名。
fn tab_fetches(tab: usize) -> &'static [(&'static str, &'static str)] {
    // 页签从 10 个扩到 16 个（首页/地图/公网/体检/监控/配色插进来），这里的旧编号整体后移，
    // 先把新索引映射回旧索引，下面那批 arm 就不用整体重写；新插进来的五页单独给数据。
    match tab {
        0 => &[("system", "/api/system")],
        3 => &[("worlds", "/api/instances/{name}/worlds")],
        6 => &[("tunnel", "/api/instances/{name}/tunnel")],
        7 => &[
            ("diagnose", "/api/instances/{name}/diagnose?public=false"),
            ("audit", "/api/instances/{name}/startup-audit?tail=400"),
        ],
        14 => &[("monitor", "/api/monitor")],
        15 => &[],
        _ => tab_fetches_legacy(match tab {
            2 => 1,
            4 => 2,
            5 => 3,
            8 => 4,
            9 => 5,
            10 => 6,
            11 => 7,
            12 => 8,
            13 => 9,
            other => other,
        }),
    }
}

fn tab_fetches_legacy(tab: usize) -> &'static [(&'static str, &'static str)] {
    match tab {
        1 => &[
            ("pack", "/api/instances/{name}/pack"),
            ("mods", "/api/instances/{name}/mods"),
        ],
        2 => &[
            ("players", "/api/instances/{name}/players"),
            ("whitelist", "/api/instances/{name}/whitelist"),
            ("ops", "/api/instances/{name}/ops"),
        ],
        3 => &[
            ("plugins", "/api/instances/{name}/plugins"),
            ("recommend", "/api/instances/{name}/recommend"),
        ],
        // 体检 / 启动审计 / 跑分都放在「工具」页（它们就是工具，不是托管策略）
        // 顺序有讲究：/tools 要统计几千个文件（常见十几秒），放最前面会把整轮轮询拖住，
        // 后面几个快接口就一直拿不到数据。快接口在前，慢的垫底。
        4 => &[
            ("gb", "/api/geekbench"),
            ("audit", "/api/instances/{name}/startup-audit?tail=400"),
        ("gpu", "/api/gpu"),
            ("diagnose", "/api/instances/{name}/diagnose?public=false"),
            ("memory", "/api/instances/{name}/memory"),
            ("tools", "/api/instances/{name}/tools"),
        ],
        5 => &[
            ("host", "/api/host"),
            ("backups", "/api/instances/{name}/backups"),
            ("policy", "/api/instances/{name}/policy"),
        ],
        6 => &[
            ("detail", "/api/instances/{name}"),
            ("props", "/api/instances/{name}/properties"),
            ("update", "/api/update"),
            #[cfg(target_os = "linux")]
            ("balloon", "/api/memory/balloon"),
        ],
        7 => &[("search", "/api/search?q=optimized&limit=12&sort=downloads")],
        8 => &[("tasks", "/api/tasks")],
        9 => &[
            ("detail", "/api/instances/{name}"),
            ("stats", "/api/instances/{name}/stats"),
            ("worlds", "/api/instances/{name}/worlds"),
        ],
        _ => &[],
    }
}

/// 页签数据线程：窗口模式下每 1.5 秒拉一次「当前页签 + 当前实例」，
/// 换页签/换实例时立刻重拉（因为界面已经把那两个写进 focus 了）。
fn spawn_page_poller(state: Arc<Mutex<Shared>>, waker: Waker, focus: Arc<Mutex<(usize, usize)>>) {
    let _ = thread::Builder::new().name("mcauto-page".into()).spawn(move || {
        let mut last: Option<(usize, usize)> = None;
        loop {
            let (tab, sel) = {
                let f = focus.lock().unwrap_or_else(|e| e.into_inner());
                *f
            };
            if tab == 0 {
                last = Some((tab, sel));
                thread::sleep(POLL_PAGES);
                continue;
            }
            let name = {
                let g = state.lock().unwrap_or_else(|e| e.into_inner());
                g.servers.get(sel).map(|s| s.name.clone())
            };
            if name.is_some() || tab == 14 {
                let name = name.as_deref().unwrap_or_default();
                let mut got: HashMap<String, Value> = HashMap::new();
                trace(&format!("page tab={tab} sel={sel} name={name}"));
                for (key, path) in tab_fetches(tab) {
                    let path = path.replace("{name}", name);
                    if let Ok((200, body)) = http_get(&path) {
                        if let Ok(v) = serde_json::from_str::<Value>(&body) {
                            got.insert((*key).to_string(), v);
                        }
                    }
                }
                if !got.is_empty() {
                    let mut g = state.lock().unwrap_or_else(|e| e.into_inner());
                    g.pages.extend(got);
                    g.stamp += 1;
                    drop(g);
                    waker();
                }
            }
            thread::sleep(if last == Some((tab, sel)) { POLL_PAGES } else { Duration::from_millis(150) });
            last = Some((tab, sel));
        }
    });
}

// ---------------------------------------------------------------- 取值小工具

/// 按 `a.b.c` 取一层层字段。缺了就返回 None，绝不 panic。
fn walk<'a>(v: &'a Value, path: &str) -> Option<&'a Value> {
    let mut cur = v;
    for part in path.split('.') {
        if part.is_empty() {
            continue;
        }
        cur = cur.get(part)?;
    }
    Some(cur)
}

fn s_of(v: &Value, path: &str) -> String {
    match walk(v, path) {
        Some(Value::String(s)) => s.clone(),
        Some(Value::Bool(b)) => {
            if *b {
                "是".to_string()
            } else {
                "否".to_string()
            }
        }
        Some(Value::Number(n)) => n.to_string(),
        Some(Value::Null) | None => String::new(),
        Some(other) => other.to_string(),
    }
}

fn n_of(v: &Value, path: &str) -> f64 {
    walk(v, path).and_then(|x| x.as_f64()).unwrap_or(0.0)
}

/// 依次试几个字段名，返回第一个非空字符串。
///
/// 后端换过几次字段名（任务 `title`→`label`、策略 `keep_backups`→`backup_keep`、
/// 导出包 `name`→`file`、公网 `running`→`alive`），两边版本一旦错开，页面就会
/// 显示成空白——那比显示"旧字段"更糟。所以这里同时认新旧两个名字。
fn first_s(v: &Value, keys: &[&str]) -> String {
    for k in keys {
        let s = s_of(v, k);
        if !s.is_empty() {
            return s;
        }
    }
    String::new()
}

/// 同上，数字版；都缺时返回 None（用来区分"真的是 0"和"没有这个字段"）。
fn first_n(v: &Value, keys: &[&str]) -> Option<f64> {
    keys.iter().find_map(|k| walk(v, k).and_then(|x| x.as_f64()))
}

fn arr_of<'a>(v: &'a Value, path: &str) -> &'a [Value] {
    walk(v, path)
        .and_then(|x| x.as_array())
        .map(|a| a.as_slice())
        .unwrap_or(&[])
}

/// 字节数 → 人类可读（面板里所有体积都是字节）
fn hb(bytes: f64) -> String {
    if bytes >= 1073741824.0 {
        format!("{:.1} GB", bytes / 1073741824.0)
    } else if bytes >= 1048576.0 {
        format!("{:.0} MB", bytes / 1048576.0)
    } else if bytes >= 1024.0 {
        format!("{:.0} KB", bytes / 1024.0)
    } else {
        format!("{bytes:.0} B")
    }
}

/// 毫字节（面板里内存/磁盘常用 MB）→ 人类可读
fn hm(mb: f64) -> String {
    if mb >= 1024.0 {
        format!("{:.1} GB", mb / 1024.0)
    } else {
        format!("{mb:.0} MB")
    }
}

fn page_of<'a>(snap: &'a Shared, key: &str) -> Option<&'a Value> {
    snap.pages.get(key)
}

// ---------------------------------------------------------------- 通用组件

fn h3(t: &tok::Theme, s: &str, accent: Color) -> El {
    row()
        .w_full()
        .gap(8.0)
        .center_y()
        .child(el().size(6.0, 6.0).radius(3.0).fill(accent))
        .child(text(s.to_string()).font(type_::TITLE).color(t.text))
        .child(spacer())
}

fn card(key: &str, t: &tok::Theme, title: &str, sub: &str, accent: Color, width: f32, rows: Vec<El>) -> El {
    let mut head = row().w_full().gap(8.0).center_y();
    head = head.child(el().size(6.0, 6.0).radius(3.0).fill(accent));
    head = head.child(text(title.to_string()).font(type_::TITLE).color(t.text));
    head = head.child(spacer());
    if !sub.is_empty() {
        head = head.child(
            text(sub.to_string())
                .font(type_::LABEL)
                .color(t.text_secondary.alpha(0.8)),
        );
    }
    let mut c = col()
        .w(width)
        .padding(tok::space::S3)
        .gap(8.0)
        .radius(tok::radius::LG)
        .continuous_corners()
        .fill(Color::WHITE.alpha(0.035))
        .border(1.0, Color::WHITE.alpha(0.07))
        .child(head);
    for r in rows {
        c = c.child(r);
    }
    c
}

/// 一行「标签 …… 值」
fn kv(t: &tok::Theme, label: &str, value: String) -> El {
    row()
        .w_full()
        .gap(10.0)
        .center_y()
        .child(
            text(label.to_string())
                .font(type_::LABEL)
                .color(t.text_secondary.alpha(0.9))
                .w(88.0),
        )
        .child(
            text(value)
                .font(type_::BODY)
                .color(t.text)
                .truncate(),
        )
        .child(spacer())
}

/// 一行「名字 …… 右侧次要信息」（列表项）
///
/// 名字那一格必须 `grow + shrink`：只 grow 不 shrink 时，名字一长就把整行撑出卡片，
/// 右边的点/次要信息被挤到可视区外，不同行看着就"没对齐"。
fn item(t: &tok::Theme, key: String, name: String, meta: String, dot: Option<bool>) -> El {
    let mut r = row()
        .key(key)
        .w_full()
        .h(28.0)
        .gap(8.0)
        .center_y()
        .child(
            text(name)
                .font(TextStyle::new(13.0, 500.0))
                .color(t.text)
                .truncate()
                .grow(1.0)
                .shrink(),
        );
    if let Some(on) = dot {
        r = r.child(
            el().w(8.0).center().child(
                el()
                    .size(6.0, 6.0)
                    .radius(3.0)
                    .fill(if on { c(0x34, 0xd3, 0x99, 1.0) } else { Color::WHITE.alpha(0.2) }),
            ),
        );
    }
    if !meta.is_empty() {
        r = r.child(
            text(meta)
                .font(type_::MONO_CAPTION.mono())
                .color(t.text_secondary.alpha(0.85))
                .truncate(),
        );
    }
    r
}

fn note(t: &tok::Theme, s: &str) -> El {
    text(s.to_string())
        .font(TextStyle::new(12.0, 400.0))
        .color(t.text_secondary.alpha(0.75))
        .truncate()
}

/// 下载量：11,600,000 → "1160 万"；不到一万就原样
fn wan(n: f64) -> String {
    if n >= 10000.0 {
        let v = n / 10000.0;
        if v >= 100.0 {
            format!("{v:.0} 万")
        } else {
            format!("{v:.1} 万")
        }
    } else {
        format!("{n:.0}")
    }
}

fn empty(t: &tok::Theme, s: &str) -> El {
    text(s.to_string())
        .font(type_::BODY)
        .color(t.text_secondary.alpha(0.6))
}

/// 一根横向占比条（磁盘去向、堆占用都用它）
fn bar(t: &tok::Theme, label: &str, frac: f32, meta: String, accent: Color) -> El {
    let w = 220.0f32;
    row()
        .w_full()
        .h(22.0)
        .gap(10.0)
        .center_y()
        .child(
            text(label.to_string())
                .font(type_::LABEL)
                .color(t.text_secondary.alpha(0.9))
                .w(96.0),
        )
        .child(
            el()
                .w(w)
                .h(6.0)
                .radius(3.0)
                .fill(t.control_track)
                .child(
                    el()
                        .w(w * frac.clamp(0.02, 1.0))
                        .h(6.0)
                        .radius(3.0)
                        .linear_gradient(1.5708, [(0.0, accent), (1.0, accent.alpha(0.45))]),
                ),
        )
        .child(spacer())
        .child(
            text(meta)
                .font(type_::MONO_CAPTION.mono())
                .color(t.text_secondary.alpha(0.85)),
        )
}

fn page_root(children: Vec<El>) -> El {
    let mut c = col().w_full().h_full().padding(16.0).gap(12.0);
    for x in children {
        c = c.child(x);
    }
    c
}

fn need_server(t: &tok::Theme) -> El {
    page_root(vec![card(
        "no-server",
        t,
        "先在左边选一台服务器",
        "",
        Color::WHITE.alpha(0.3),
        560.0,
        vec![note(t, "从左侧选择一个服务器以查看内容。")],
    )])
}

// ---------------------------------------------------------------- 各页签

fn page_pack(snap: &Shared, t: &tok::Theme, accent: Color) -> El {
    let Some(pack) = page_of(snap, "pack") else {
        return page_root(vec![card("p-loading", t, "整合包", "", accent, 560.0, vec![empty(t, "正在读整合包信息…")])]);
    };
    let name = s_of(pack, "name");
    let loader = s_of(pack, "loader");
    let mc = s_of(pack, "minecraft");
    let lv = s_of(pack, "loader_version");
    let installed = s_of(pack, "installed_version");
    let latest = s_of(pack, "latest_version");
    let update = walk(pack, "update_available").and_then(|v| v.as_bool()).unwrap_or(false);
    let mut rows = vec![
        kv(t, "整合包", if name.is_empty() { "（没有装整合包）".into() } else { name }),
        kv(t, "版本", format!("{installed}{}", if update { format!("   →   {latest} 可更新") } else { String::new() })),
        kv(t, "运行环境", format!("{loader} {lv} · Minecraft {mc}")),
        kv(t, "下载/关注", format!("{} · {} 关注", wan(n_of(pack, "downloads")), n_of(pack, "follows"))),
    ];
    let desc = s_of(pack, "description");
    if !desc.is_empty() {
        rows.push(note(t, &desc.chars().take(160).collect::<String>()));
    }
    let mut mods_rows = Vec::new();
    if let Some(mods) = page_of(snap, "mods") {
        let list = arr_of(mods, "mods");
        mods_rows.push(kv(
            t,
            "已装",
            format!("{} 个 · 共 {}", n_of(mods, "count"), hb(n_of(mods, "total_bytes"))),
        ));
        if list.is_empty() {
            mods_rows.push(empty(t, "mods/ 里还没有 jar。"));
        }
        for (i, m) in list.iter().take(10).enumerate() {
            mods_rows.push(item(
                t,
                format!("mod-{i}"),
                s_of(m, "name"),
                format!("{} · {}", s_of(m, "version"), hb(n_of(m, "size"))),
                Some(walk(m, "enabled").and_then(|v| v.as_bool()).unwrap_or(true)),
            ));
        }
        if list.len() > 10 {
            mods_rows.push(note(t, &format!("还有 {} 个没显示（面板的整合包页可以看全）", list.len() - 10)));
        }
    }
    page_root(vec![
        card("pack-card", t, "整合包", &s_of(pack, "slug"), accent, 820.0, rows),
        card("pack-mods", t, "模组清单", &format!("{} 个", n_of(mods_count(snap), "count")), accent, 820.0, mods_rows),
    ])
}

fn mods_count(snap: &Shared) -> &Value {
    page_of(snap, "mods").unwrap_or(&Value::Null)
}

fn page_players(snap: &Shared, t: &tok::Theme, accent: Color) -> El {
    let Some(p) = page_of(snap, "players") else {
        return page_root(vec![card("pl-loading", t, "玩家", "", accent, 560.0, vec![empty(t, "正在读在线玩家…")])]);
    };
    let online = n_of(p, "online");
    let max = n_of(p, "max");
    let names = arr_of(p, "names");
    let mut left = vec![kv(t, "在线", format!("{online:.0} / {max:.0}"))];
    if names.is_empty() {
        left.push(empty(t, "现在没有人在线。"));
    } else {
        for (i, n) in names.iter().take(14).enumerate() {
            let who = n.as_str().unwrap_or("").to_string();
            left.push(item(t, format!("pl-{i}"), who, String::new(), Some(true)));
        }
    }
    let mut right = vec![];
    let wl = page_of(snap, "whitelist").map(|v| arr_of(v, "names").len()).unwrap_or(0);
    let ops = page_of(snap, "ops").map(|v| arr_of(v, "names").len()).unwrap_or(0);
    right.push(kv(t, "白名单", format!("{wl} 人")));
    for (i, n) in page_of(snap, "whitelist").map(|v| arr_of(v, "names")).unwrap_or(&[]).iter().take(8).enumerate() {
        right.push(item(t, format!("wl-{i}"), n.as_str().unwrap_or("").to_string(), String::new(), None));
    }
    right.push(kv(t, "管理员", format!("{ops} 人")));
    for (i, n) in page_of(snap, "ops").map(|v| arr_of(v, "names")).unwrap_or(&[]).iter().take(8).enumerate() {
        right.push(item(t, format!("op-{i}"), n.as_str().unwrap_or("").to_string(), String::new(), None));
    }
    page_root(vec![row()
        .w_full()
        .gap(12.0)
        .child(card("pl-online", t, "在线玩家", "", accent, 404.0, left))
        .child(card("pl-lists", t, "白名单 / 管理员", "", accent, 404.0, right))])
}

fn page_plugins(snap: &Shared, t: &tok::Theme, accent: Color) -> El {
    let mut left = vec![];
    if let Some(pl) = page_of(snap, "plugins") {
        left.push(kv(t, "已装", format!("{} 个 · {}", n_of(pl, "count"), hb(n_of(pl, "total_bytes")))));
        if walk(pl, "can_install").and_then(|v| v.as_bool()) == Some(false) {
            left.push(note(t, "这个服务端是 Fabric，装不了 Bukkit 系插件（插件只能装在 Paper/Purpur/Spigot 上）。"));
        }
        let list = arr_of(pl, "plugins");
        if list.is_empty() {
            left.push(empty(t, "plugins/ 是空的。"));
        }
        for (i, x) in list.iter().take(9).enumerate() {
            // 后端没有 enabled 字段（插件装上就是启用），所以只在明确给了 false 时标"停用"。
            let enabled = !matches!(x.get("enabled").and_then(|v| v.as_bool()), Some(false));
            left.push(item(
                t,
                format!("plugin-{i}"),
                s_of(x, "name"),
                format!(
                    "{} · {}{}",
                    s_of(x, "version"),
                    hb(n_of(x, "size")),
                    if enabled { "" } else { " · 停用" }
                ),
                Some(enabled),
            ));
        }
    } else {
        left.push(empty(t, "正在读插件…"));
    }
    let mut right = vec![];
    if let Some(rec) = page_of(snap, "recommend") {
        right.push(kv(t, "推荐组", format!("{} · 已装 {}/{}", s_of(rec, "group"), n_of(rec, "installed_count"), n_of(rec, "total"))));
        for (i, x) in arr_of(rec, "items").iter().take(8).enumerate() {
            right.push(item(
                t,
                format!("rec-{i}"),
                s_of(x, "title"),
                if walk(x, "installed").and_then(|v| v.as_bool()).unwrap_or(false) { "已装".into() } else { s_of(x, "downloads") },
                None,
            ));
        }
    } else {
        right.push(empty(t, "正在读推荐…"));
    }
    page_root(vec![row()
        .w_full()
        .gap(12.0)
        .child(card("plg-installed", t, "已装插件", "", accent, 404.0, left))
        .child(card("plg-recommend", t, "推荐", "", accent, 404.0, right))])
}

/// 一条体检/审计条目的行首标记与颜色。
fn level_mark(level: &str) -> &'static str {
    match level {
        "error" => "✗",
        "warn" => "!",
        _ => "·",
    }
}

/// 体检卡：分数 + 错误/警告 + 前几条问题与它们的修法。
fn card_diagnose(snap: &Shared, t: &tok::Theme, accent: Color, name: &str, take: usize, width: f32) -> El {
    let mut rows = vec![];
    match page_of(snap, "diagnose") {
        Some(d) => {
            rows.push(kv(t, "评分", format!("{} 分", n_of(d, "score"))));
            rows.push(kv(
                t,
                "错误 / 警告 / 提示",
                format!("{} / {} / {}", n_of(d, "errors"), n_of(d, "warns"), n_of(d, "infos")),
            ));
            let items = arr_of(d, "items");
            if items.is_empty() {
                rows.push(note(t, "没发现问题。"));
            }
            for it in items.iter().take(take) {
                rows.push(item(
                    t,
                    format!("dg-{}", s_of(it, "id")),
                    format!("{} {}", level_mark(&s_of(it, "level")), s_of(it, "title")),
                    s_of(it, "detail"),
                    None,
                ));
                let fix = s_of(it, "fix");
                if !fix.is_empty() {
                    rows.push(note(t, &format!("→ {fix}")));
                }
            }
            let path = format!("/api/instances/{name}/diagnose/fix");
            rows.push(
                row().gap(8.0).child(
                    chip("修复可修复项", true, t, accent)
                        .on_press(move |st: &mut State| st.queue_cmd(&path, r#"{"ids":[]}"#, "体检修复")),
                ),
            );
        }
        None => rows.push(empty(t, "还没拿到体检结果。")),
    }
    card("tl-diag", t, "体检", "启动 / 连通 / 性能 / 内容", accent, width, rows)
}

/// 启动审计卡：把最近一次启动日志里所有能对上号的问题逐条列出来。
fn card_audit(snap: &Shared, t: &tok::Theme, accent: Color) -> El {
    let mut rows = vec![];
    match page_of(snap, "audit") {
        Some(a) => {
            rows.push(kv(t, "扫过的日志行", n_of(a, "lines").to_string()));
            let items = arr_of(a, "items");
            if items.is_empty() {
                rows.push(note(t, "启动过程中没发现能对上号的问题。"));
            }
            for it in items.iter().take(4) {
                rows.push(item(
                    t,
                    format!("au-{}", s_of(it, "id")),
                    format!("{} {}", level_mark(&s_of(it, "level")), s_of(it, "title")),
                    s_of(it, "sample"),
                    None,
                ));
                for f in arr_of(it, "fixes").iter().take(2) {
                    rows.push(note(t, &format!("→ {}", f.as_str().unwrap_or(""))));
                }
            }
        }
        None => rows.push(empty(t, "还没有审计结果。")),
    }
    card("tl-audit", t, "启动过程有没有报错", "只读 · 最近一次启动", accent, 392.0, rows)
}

/// 跑分卡：Geekbench（Linux 走官方脚本）+ 历史成绩。
fn card_geekbench(snap: &Shared, t: &tok::Theme, accent: Color) -> El {
    let mut rows = vec![];
    match page_of(snap, "gb") {
        Some(g) => {
            let ok = walk(g, "ok").and_then(|v| v.as_bool()).unwrap_or(false);
            if !ok {
                rows.push(note(t, &s_of(g, "why")));
            }
            if let Some(r) = walk(g, "running") {
                if walk(r, "running").and_then(|v| v.as_bool()).unwrap_or(false) {
                    rows.push(kv(
                        t,
                        "正在跑",
                        format!("GB{} · {} 秒", s_of(r, "version"), n_of(r, "elapsed")),
                    ));
                }
            }
            let hist = arr_of(g, "history");
            if hist.is_empty() && ok {
                rows.push(empty(t, "还没跑过分。"));
            }
            for h in hist.iter().take(3) {
                rows.push(item(
                    t,
                    format!("gb-{}", s_of(h, "at")),
                    format!("GB{} 单核 {} / 多核 {}", s_of(h, "version"), n_of(h, "single"), n_of(h, "multi")),
                    s_of(h, "at"),
                    None,
                ));
            }
        }
        None => rows.push(empty(t, "读不到 Geekbench 状态。")),
    }
    let mut buttons = row().gap(8.0);
    for (ver, label) in [("6", "跑 GB6"), ("5", "跑 GB5"), ("7", "跑 GB7")] {
        let path = format!("/api/geekbench/run?version={ver}");
        buttons = buttons.child(chip(label, ver == "6", t, accent).on_press(move |st: &mut State| {
            st.queue_cmd(&path, "", label)
        }));
    }
    rows.push(buttons);
    card(
        "tl-gb",
        t,
        "跑分（Geekbench）",
        "Windows 用官方 CLI，Linux 走 LeGeekbench",
        accent,
        796.0,
        rows,
    )
}

/// 卸载卡：写脚本挂后台，本程序先退，脚本再删。
fn card_datadir(snap: &Shared, st: &State, t: &tok::Theme, accent: Color) -> El {
    let page = snap.pages.get("datadir");
    let cur = page
        .map(|v| s_of(v, "data_dir"))
        .unwrap_or_else(|| "还没拿到".to_string());
    let mut rows = col().w_full().gap(6.0);
    rows = rows.child(kv(t, "当前目录", cur));
    rows = rows.child(note(
        t,
        "存档、备份、Java、缓存全在这个目录下。换盘走的是「先整个复制过去、再改指向」，中途失败不会丢东西。",
    ));
    // 手填路径：D:/E: 只是快捷入口，真正的路径由用户自己敲（UNC、挂载点、移动硬盘都行）。
    // 输入框独占一行——和按钮挤在一行时按钮会被 flex 压窄，中文标签就溢出来了。
    rows = rows.child(
        text_input(&st.dd_path, type_::BODY.lh(20.0))
            .key("dd-path")
            .label("数据目录路径")
            .single_line()
            .placeholder("手填绝对路径，例如 D:\\mcauto 或 /srv/mcauto", t.text_secondary.alpha(0.55))
            .w_full()
            .h(34.0)
            .padding(8.0)
            .radius(tok::radius::SM)
            .fill(Color::WHITE.alpha(0.05))
            .border(1.0, Color::WHITE.alpha(0.12))
            .on_edit(|s: &mut State| &mut s.dd_path),
    );
    // 点「搬过去」才动数据；输框里空着就什么都不做（面板那边也会 400，但没必要发这一趟）。
    // 用 chip() 而不是手搓：手搓的按钮文字会被画出重影（同一个 text 既当 label 又当子节点时），
    // 而 chip() 走的是全项目统一的金属键外观。
    let go = chip("搬过去", true, t, accent)
        .key("dd-go")
        .on_press(|s: &mut State| {
            let hop = s.dd_path.text.trim().to_string();
            if hop.is_empty() {
                return;
            }
            let body = format!("{{\"path\":{},\"move\":true}}", json_str(&hop));
            s.queue_cmd("/api/datadir", &body, "改数据目录");
        });
    let mut quick = row().w_full().gap(8.0).center_y().child(go);

    for (key, target) in [("dd-d", "D:\\mcauto"), ("dd-e", "E:\\mcauto")] {
        let body = format!("{{\"path\":{},\"move\":true}}", json_str(target));
        quick = quick.child(
            chip(target, false, t, accent)
                .key(key)
                .on_press(move |s: &mut State| {
                    s.queue_cmd("/api/datadir", &body, "改数据目录");
                }),
        );
    }
    rows = rows.child(quick);
    card(
        "set-datadir",
        t,
        "数据目录",
        "迁移整个数据目录",
        accent,
        392.0,
        vec![rows],
    )
}

/// 一个小 JSON 字符串字面量：路径里的 `\` 和 `"` 必须转义，否则 POST 体直接坏掉。
fn json_str(s: &str) -> String {
    let mut out = String::with_capacity(s.len() + 2);
    out.push('"');
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

/// 数据目录输入框的初值：面板已经起来就把当前目录带出来，没起来就留空让人手填。
fn datadir_seed() -> String {
    if static_mode() {
        return "D:\\mcauto".to_string();
    }
    match http_get("/api/datadir") {
        Ok((200, body)) => match serde_json::from_str::<Value>(&body) {
            Ok(v) => s_of(&v, "data_dir"),
            Err(_) => String::new(),
        },
        _ => String::new(),
    }
}

fn card_uninstall(t: &tok::Theme, accent: Color) -> El {
    let rows = vec![
        kv(t, "会删掉", "程序目录（exe / py / vendor）".to_string()),
        kv(t, "默认保留", "服务器存档、备份、日志".to_string()),
        note(t, "点了会写一个卸载脚本挂到系统里，本程序随即退出；脚本等进程真的没了才动手删。"),
        row()
            .gap(8.0)
            .child(
                chip("卸载程序", false, t, accent)
                    .on_press(|st: &mut State| st.queue_cmd("/api/uninstall", r#"{"purge_data":false}"#, "卸载程序")),
            )
            .child(
                chip("连数据一起删", false, t, accent)
                    .on_press(|st: &mut State| st.queue_cmd("/api/uninstall", r#"{"purge_data":true}"#, "连数据一起删")),
            ),
    ];
    card("set-un", t, "卸载", "移除程序与数据", accent, 800.0, rows)
}

fn page_tools(snap: &Shared, t: &tok::Theme, accent: Color, server: Option<&Server>) -> El {
    let name = server.map(|s| s.name.clone()).unwrap_or_default();
    let Some(_srv) = server else { return need_server(t) };
    let Some(tools) = page_of(snap, "tools") else {
        // 磁盘/端口还没回来时，先把体检、启动审计、跑分三张卡画出来——
        // 这三样不依赖 /tools，早早退掉会让用户以为新功能没做。
        let _ = &snap;
        let name = server.map(|s| s.name.clone()).unwrap_or_default();
        let mut cards = vec![card(
            "tl-loading",
            t,
            "工具",
            "",
            accent,
            560.0,
            vec![empty(t, "正在统计磁盘/端口…")],
        )];
        cards.push(
            row()
                .gap(12.0)
                .w_full()
                .child(card_diagnose(snap, t, accent, &name, 4, 392.0))
                .child(card_audit(snap, t, accent)),
        );
        cards.push(card_geekbench(snap, t, accent));
        return page_root(cards);
    };
    let mut disk = vec![kv(t, "目录", hb(n_of(tools, "disk.used")))];
    let sizes = walk(tools, "sizes").and_then(|v| v.as_object());
    if let Some(map) = sizes {
        // 面板给的 sizes 单位是 MB（不是字节），别拿 hb() 去格式化
        let total: f64 = map.values().filter_map(|v| v.as_f64()).sum::<f64>().max(1.0);
        let mut items: Vec<(&String, f64)> = map.iter().map(|(k, v)| (k, v.as_f64().unwrap_or(0.0))).collect();
        items.sort_by(|a, b| b.1.total_cmp(&a.1));
        for (k, v) in items.iter().take(8) {
            disk.push(bar(t, k, (v / total) as f32, hm(*v), accent));
        }
    }
    let mut ports = vec![];
    if let Some(p) = walk(tools, "ports") {
        for k in ["game", "rcon"] {
            if let Some(x) = p.get(k) {
                ports.push(kv(
                    t,
                    if k == "game" { "游戏端口" } else { "RCON" },
                    format!("{}  {}", s_of(x, "port"), if walk(x, "in_use").and_then(|v| v.as_bool()).unwrap_or(false) { "占用中" } else { "空闲" }),
                ));
            }
        }
    }
    ports.push(kv(t, "崩溃报告", format!("{} 份", arr_of(tools, "crashes").len())));
    ports.push(kv(t, "日志文件", format!("{} 个", arr_of(tools, "logs").len())));
    let mut mem = vec![];
    if let Some(m) = page_of(snap, "memory") {
        mem.push(kv(t, "已用堆", hm(n_of(m, "live.heap_used_mb"))));
        // 后端报的是启动参数里的 -Xmx（xmx_mb），老代码找 heap_max_mb 所以一直是 0。
        mem.push(kv(t, "堆上限", hm(first_n(m, &["live.xmx_mb", "live.heap_max_mb"]).unwrap_or(0.0))));
        mem.push(kv(t, "进程 RSS", hm(n_of(m, "live.rss_mb"))));
        mem.push(kv(t, "堆模式", s_of(m, "live.mode")));
        for a in arr_of(m, "advice").iter().take(3) {
            mem.push(note(t, &format!("· {}", s_of(a, "title"))));
        }
    } else {
        mem.push(empty(t, "服务没在跑时读不到堆用量。"));
    }
    page_root(vec![
        row()
            .w_full()
            .gap(12.0)
            .child(card("tl-disk", t, "磁盘都去哪了", &hb(n_of(tools, "disk.total")), accent, 404.0, disk))
            .child(card("tl-ports", t, "端口 / 日志", "", accent, 404.0, ports)),
        card("tl-mem", t, "内存怎么用的", "", accent, 820.0, mem),
    
        row()
            .w_full()
            .gap(12.0)
            .child(card_diagnose(snap, t, accent, &name, 4, 392.0))
            .child(card_audit(snap, t, accent)),
        card_geekbench(snap, t, accent),
    ])
}

fn page_host(snap: &Shared, t: &tok::Theme, accent: Color) -> El {
    let mut left = vec![];
    if let Some(h) = page_of(snap, "host") {
        left.push(kv(t, "守护进程", if walk(h, "alive").and_then(|v| v.as_bool()).unwrap_or(false) { "在跑".into() } else { "没跑".into() }));
        left.push(kv(t, "已运行", format!("{} 秒", n_of(h, "uptime_s"))));
        left.push(kv(t, "巡检间隔", format!("{} 秒", n_of(h, "tick_s"))));
        for inst in arr_of(h, "instances").iter().take(4) {
            left.push(item(
                t,
                format!("h-{}", s_of(inst, "name")),
                s_of(inst, "name"),
                format!("{} · 下次重启 {}", if walk(inst, "auto_start").and_then(|v| v.as_bool()).unwrap_or(false) { "自启" } else { "手动" }, s_of(inst, "next_restart")),
                Some(walk(inst, "running").and_then(|v| v.as_bool()).unwrap_or(false)),
            ));
        }
    } else {
        left.push(empty(t, "面板没在跑守护进程。"));
    }
    let mut right = vec![];
    if let Some(b) = page_of(snap, "backups") {
        right.push(kv(t, "备份", format!("{} 份 · {}", n_of(b, "count"), hb(n_of(b, "bytes")))));
        for (i, x) in arr_of(b, "backups").iter().take(6).enumerate() {
            right.push(item(t, format!("bk-{i}"), s_of(x, "name"), hb(n_of(x, "size")), None));
        }
    }
    if let Some(p) = page_of(snap, "policy").and_then(|v| walk(v, "policy")) {
        right.push(kv(t, "开机自启", s_of(p, "auto_start")));
        right.push(kv(t, "崩溃重启", s_of(p, "auto_restart")));
        right.push(kv(t, "每小时上限", s_of(p, "restart_burst")));
        right.push(kv(t, "保留备份", first_s(p, &["backup_keep", "keep_backups"])));
    }
    page_root(vec![row()
        .w_full()
        .gap(12.0)
        .child(card("h-state", t, "托管状态", "", accent, 404.0, left))
        .child(card("h-backup", t, "备份与策略", "", accent, 404.0, right))])
}

fn card_balloon(snap: &Shared, st: &State, t: &tok::Theme, accent: Color) -> El {
    let Some(page) = page_of(snap, "balloon") else {
        return card("st-balloon", t, "气球驱动", "", accent, 820.0, vec![note(t, "暂未读取到驱动状态。")]);
    };
    let driver = &page["driver"];
    let mut rows = vec![note(t, &s_of(&page["virt"], "title")), note(t, &s_of(driver, "reason"))];
    if driver["can_install"].as_bool() == Some(true) {
        rows.push(chip("安装（加载模块）", false, t, accent).on_press(|s: &mut State| {
            s.queue_cmd("/api/memory/balloon/driver", r#"{"action":"install"}"#, "加载气球模块");
        }));
    }
    if driver["can_uninstall"].as_bool() == Some(true) {
        if st.balloon_confirm {
            let disclaimer = s_of(driver, "disclaimer");
            if !disclaimer.is_empty() {
                rows.push(text(disclaimer).color(t.text_secondary).wrap());
                let body = serde_json::json!({"action":"uninstall", "confirmation":driver["confirmation"]}).to_string();
                rows.push(chip("已阅读，确认卸载", true, t, accent).on_press(move |s: &mut State| {
                    s.balloon_confirm = false;
                    s.queue_cmd("/api/memory/balloon/driver", &body, "卸载气球模块");
                }));
            }
            rows.push(chip("取消", false, t, accent).on_press(|s: &mut State| s.balloon_confirm = false));
        } else {
            rows.push(chip("卸载模块…", false, t, accent).on_press(|s: &mut State| s.balloon_confirm = true));
        }
    }
    card("st-balloon", t, "气球驱动", "", accent, 820.0, rows)
}

fn page_settings(snap: &Shared, st: &State, t: &tok::Theme, accent: Color, server: Option<&Server>) -> El {
    let Some(srv) = server else { return need_server(t) };
    let mut inst = vec![
        kv(t, "实例", srv.name.clone()),
        kv(t, "堆内存", srv.memory.clone()),
        kv(t, "端口", srv.port.to_string()),
        kv(t, "Java", s_of(page_of(snap, "detail").unwrap_or(&Value::Null), "java")),
        kv(t, "目录", s_of(page_of(snap, "detail").unwrap_or(&Value::Null), "path")),
    ];
    inst.push(note(t, "需重启后生效"));
    inst.push(note(t, "堆内存写法：6G / 6144 / 5120M（裸数字按 MB）"));
    let mut props = vec![];
    if let Some(p) = page_of(snap, "props") {
        for (label, key) in [
            ("MOTD", "motd"),
            ("最大玩家", "max-players"),
            ("正版验证", "online-mode"),
            ("端口", "server-port"),
            ("难度", "difficulty"),
            ("视距", "view-distance"),
        ] {
            props.push(kv(t, label, s_of(p, &format!("properties.{key}"))));
        }
    } else {
        props.push(empty(t, "读不到 server.properties。"));
    }
    let mut upd = vec![];
    if let Some(u) = page_of(snap, "update") {
        let newer = walk(u, "newer").and_then(|v| v.as_bool()).unwrap_or(false);
        upd.push(kv(t, "当前", s_of(u, "current")));
        upd.push(kv(t, "最新", s_of(u, "latest")));
        upd.push(kv(t, "状态", if newer { "有新版本，可以更新".into() } else { "已经是最新".into() }));
        let notes = s_of(u, "notes");
        if !notes.is_empty() {
            let brief: String = notes.lines().filter(|l| !l.trim().is_empty()).take(4).collect::<Vec<_>>().join("  ");
            upd.push(note(t, &brief.chars().take(220).collect::<String>()));
        }
        let mut buttons = row().w_full().gap(8.0);
        buttons = buttons.child(
            chip("检查更新", false, t, accent)
                .key("upd-check")
                .on_press(|s: &mut State| {
                    s.queue_cmd("/api/update/check", "{}", "检查更新");
                }),
        );
        if newer {
            buttons = buttons.child(
                chip("下载并准备安装", true, t, accent)
                    .key("upd-apply")
                    .on_press(|s: &mut State| {
                        s.queue_cmd("/api/update/apply", "{}", "下载新版本");
                    }),
            );
        }
        upd.push(buttons);
        upd.push(note(
            t,
            "点「下载并准备安装」会把新版本解到 .mcauto-update，并在包目录写一个 apply-update.cmd；关掉 mcauto 后双击它完成替换（Windows 换不掉正在运行的 exe）。",
        ));
    } else {
        upd.push(empty(t, "还没查过更新。"));
    }
    let mut cards = vec![
        row()
            .w_full()
            .gap(12.0)
            .child(card("st-inst", t, "实例设置", "", accent, 404.0, inst))
            .child(card("st-props", t, "服务器属性", "只读", accent, 404.0, props)),
        card("st-upd", t, "关于与更新", &format!("v{VERSION}"), accent, 820.0, upd),
        // 数据目录与卸载各自占一整行：并排放两张大卡片会超出内容宽，
        // 右半部分被刻度栏挤出去（用户报的"侧栏挡住主页面"就是这么来的）。
        row().w_full().child(card_datadir(snap, st, t, accent)),
    ];
    if cfg!(target_os = "linux") {
        cards.push(row().w_full().child(card_balloon(snap, st, t, accent)));
    }
    cards.push(row().w_full().child(card_uninstall(t, accent)));
    page_root(cards)
}

fn page_discover(snap: &Shared, t: &tok::Theme, accent: Color) -> El {
    let Some(s) = page_of(snap, "search") else {
        return page_root(vec![card("dc-loading", t, "发现", "", accent, 560.0, vec![empty(t, "正在搜整合包…")])]);
    };
    let packs = arr_of(s, "packs");
    let mut rows = vec![kv(t, "共", format!("{} 个服务端整合包（按下载量）", n_of(s, "total")))];
    if packs.is_empty() {
        rows.push(empty(t, "没搜到。"));
    }
    for (i, p) in packs.iter().take(10).enumerate() {
        rows.push(item(
            t,
            format!("dc-{i}"),
            s_of(p, "title"),
            format!("{} · {}", wan(n_of(p, "downloads")), s_of(p, "loaders")),
            walk(p, "server_ok").and_then(|v| v.as_bool()),
        ));
    }
    rows.push(note(t, "可在「发现」页安装；此处仅展示。"));
    page_root(vec![card("dc-list", t, "发现 · 优化向整合包", "Modrinth", accent, 820.0, rows)])
}

/// 首页：整机状态 + 服务器卡片，和网页版"总览"对齐。
fn page_home(snap: &Shared, t: &tok::Theme, accent: Color) -> El {
    let sys = snap.pages.get("system");
    let mut rows = vec![];
    if let Some(s) = sys {
        rows.push(kv(t, "主机", s_of(s, "host")));
        rows.push(kv(t, "CPU", format!("{} 线程 · {:.0}%", n_of(s, "cpu_count"), n_of(s, "cpu_percent"))));
        rows.push(kv(
            t,
            "内存",
            format!("{:.1} / {:.1} GB", n_of(s, "mem_used_mb") / 1024.0, n_of(s, "mem_total_mb") / 1024.0),
        ));
        rows.push(kv(t, "磁盘可写", hm(n_of(s, "disk.free") / 1048576.0)));
    } else {
        rows.push(note(t, "读取主机状态…"));
    }
    let mut list = col().w_full();
    for sv in snap.servers.iter() {
        list = list.child(item(
            t,
            format!("home-{}", sv.name),
            sv.name.clone(),
            format!("{} · {} · {}{}", sv.loaders, sv.minecraft, sv.memory,
                if sv.running { format!(" · 运行中 pid {}", sv.pid.unwrap_or(0)) } else { String::new() }),
            Some(sv.running),
        ));
    }
    if snap.servers.is_empty() {
        list = list.child(empty(t, "暂无服务器，从左上角新建"));
    }
    page_root(vec![
        row()
            .w_full()
            .gap(12.0)
            .child(card("home-sys", t, "这台机器", "", accent, 380.0, rows))
            .child(card("home-list", t, "服务器", "", accent, 392.0, vec![list])),
    ])
}

/// 地图：世界列表 + 导出记录（和网页版”地图”页对齐）。
fn page_worlds(snap: &Shared, t: &tok::Theme, accent: Color) -> El {
    let Some(w) = snap.pages.get("worlds") else {
        return page_root(vec![empty(t, "读不到世界信息")]);
    };
    let mut rows = vec![kv(t, "主世界", s_of(w, "level_name"))];
    if let Some(arr) = w.get("worlds").and_then(|v| v.as_array()) {
        for x in arr.iter().take(6) {
            rows.push(item(
                t,
                format!("w-{}", s_of(x, "name")),
                s_of(x, "name"),
                format!("{} · {} 个文件{}", hm(n_of(x, "bytes") / 1048576.0), n_of(x, "files"), if x.get("main").and_then(|v| v.as_bool()).unwrap_or(false) { " · 主世界" } else { "" }),
                None,
            ));
        }
    }
    let mut exp = vec![];
    if let Some(arr) = w.get("exports").and_then(|v| v.as_array()) {
        for x in arr.iter().take(4) {
            // 后端给的是 file/bytes（文件名 + 字节数），不是 name/size。
            let file = first_s(x, &["file", "name"]);
            let bytes = first_n(x, &["bytes", "size"]).unwrap_or(0.0);
            exp.push(item(t, format!("e-{file}"), file, hm(bytes / 1048576.0), None));
        }
    }
    if exp.is_empty() {
        exp.push(note(t, "还没有导出过存档"));
    }
    page_root(vec![
        row()
            .w_full()
            .gap(12.0)
            .child(card("worlds", t, "世界", "", accent, 380.0, rows))
            .child(card("worlds-exp", t, "导出过的存档", "", accent, 392.0, exp)),
    ])
}

/// 公网：当前穿透方案与状态（对齐网页版”公网”页）。
fn page_tunnel(snap: &Shared, t: &tok::Theme, accent: Color) -> El {
    let Some(v) = snap.pages.get("tunnel") else {
        return page_root(vec![empty(t, "读不到公网状态")]);
    };
    let kind = s_of(v, "provider");
    // 后端隧道状态叫 alive（进程还活着），老代码找的是 running，所以永远显示"未运行"。
    let alive = v
        .get("alive")
        .or_else(|| v.get("running"))
        .and_then(|x| x.as_bool())
        .unwrap_or(false);
    let addr = s_of(v, "address");
    let mut rows = vec![
        kv(t, "方案", if kind.is_empty() { "未开启".into() } else { kind }),
        kv(t, "状态", if alive { "运行中".into() } else { "未运行".into() }),
        kv(t, "公网地址", if addr.is_empty() { "—".into() } else { addr }),
    ];
    let mut hints = vec![];
    if !alive {
        hints.push("未启用穿透。方案与参数在网页版「公网」页配置，此处仅显示状态。");
    }
    if hints.is_empty() {
        hints.push("家用宽带需端口映射；云服务器可直接开放端口。详见网页版「公网」页。");
    }
    for h in hints {
        rows.push(note(t, h));
    }
    page_root(vec![card("tunnel", t, "公网穿透", "", accent, 392.0, rows)])
}

/// 体检：整份诊断清单 + 一键修（把工具页的卡片展开成整页）。
/// 体检：整页就是工具页那张卡的展开版——同样的一键修，但条目全放出来。
///
/// 以前这里是另写一遍的只读清单，结果「体检页能看不能修、工具页能修看不全」，
/// 现在两处共用 `card_diagnose`，改一处两边都跟着变。
fn page_doctor(snap: &Shared, t: &tok::Theme, accent: Color, server: Option<&Server>) -> El {
    let Some(srv) = server else { return need_server(t) };
    let name = srv.name.clone();
    let mut cards = vec![card_diagnose(snap, t, accent, &name, 40, 820.0)];
    // 体检结果是 1.5s 轮询来的，想立刻复查就重打一次 /diagnose。
    let path = format!("/api/instances/{name}/diagnose");
    cards.push(
        row().gap(8.0).child(
            chip("重新体检", false, t, accent)
                .key("doc-again")
                .on_press(move |st: &mut State| st.queue_cmd(&path, "", "重新体检")),
        ),
    );
    page_root(cards)
}

/// 配色：六套选一个，选中立即全窗口生效。
fn page_palette(_snap: &Shared, t: &tok::Theme, accent: Color) -> El {
    let cur = PAL_ID.load(std::sync::atomic::Ordering::Relaxed);
    let mut rows = vec![];
    for (i, p) in palettes().iter().enumerate() {
        rows.push(
            item(t, format!("pal-{i}"), p.name.to_string(),
                if i == cur { "当前".into() } else { "应用此配色".into() },
                Some(i == cur))
            .on_press(move |_: &mut State| {
                PAL_ID.store(i, std::sync::atomic::Ordering::Relaxed);
            }),
        );
    }
    page_root(vec![card("palette", t, "总体配色", "换的是整套：底色 / 面板 / 强调色 / 金属条", accent, 392.0, rows)])
}

fn page_tasks(snap: &Shared, t: &tok::Theme, accent: Color) -> El {
    let mut rows = vec![];
    match page_of(snap, "tasks") {
        Some(Value::Array(list)) if !list.is_empty() => {
            for (i, x) in list.iter().take(10).enumerate() {
                let label = first_s(x, &["label", "title"]);
                let state = s_of(x, "state");
                // 后端的状态词是 running / ok / error，直接显示太机器味。
                let zh = match state.as_str() {
                    "running" => "进行中",
                    "ok" | "done" => "完成",
                    "error" | "fail" => "失败",
                    "" => "排队中",
                    _ => state.as_str(),
                };
                // 后端不报百分比（只有 running/ok/error 三态），所以有就显示、没有就不编。
                let sub = match first_n(x, &["percent"]) {
                    Some(p) => format!("{zh} · {p:.0}%"),
                    None => zh.to_string(),
                };
                rows.push(item(
                    t,
                    format!("tk-{i}"),
                    if label.is_empty() { "（没有名字的任务）".to_string() } else { label },
                    sub,
                    Some(matches!(state.as_str(), "ok" | "done")),
                ));
                // 失败原因基本都在 tail 的最后一行，比"失败"两个字有用得多。
                if state == "error" || state == "fail" {
                    let tail = s_of(x, "tail");
                    if let Some(last) = tail.lines().rev().find(|l| !l.trim().is_empty()) {
                        rows.push(note(t, &format!("↳ {}", last.trim())));
                    }
                }
            }
        }
        _ => rows.push(empty(t, "没有正在跑的任务。装整合包、换版本、跑分都会在这里排队。")),
    }
    page_root(vec![card("tk-list", t, "任务", "", accent, 820.0, rows)])
}

fn page_info(snap: &Shared, t: &tok::Theme, accent: Color, server: Option<&Server>) -> El {
    let Some(srv) = server else { return need_server(t) };
    let detail = page_of(snap, "detail").cloned().unwrap_or(Value::Null);
    let left = vec![
        kv(t, "名称", srv.name.clone()),
        kv(t, "运行中", if srv.running { "是".into() } else { "否".into() }),
        kv(t, "PID", walk(&detail, "pid").map(|v| v.to_string()).unwrap_or_default()),
        kv(t, "加载器", srv.loaders.clone()),
        kv(t, "MC", srv.minecraft.clone()),
        kv(t, "堆", srv.memory.clone()),
        kv(t, "端口", srv.port.to_string()),
        kv(t, "RCON", s_of(&detail, "rcon_port")),
        kv(t, "创建", s_of(&detail, "created")),
        kv(t, "目录", s_of(&detail, "path")),
    ];
    let mut right = vec![];
    if let Some(st) = page_of(snap, "stats") {
        right.push(kv(t, "CPU", format!("{:.0}%", n_of(st, "cpu_percent"))));
        right.push(kv(t, "内存", hm(n_of(st, "rss_mb"))));
        right.push(kv(t, "线程", format!("{:.0}", n_of(st, "threads"))));
        right.push(kv(t, "运行时长", s_of(st, "uptime_text")));
        right.push(kv(t, "TPS", s_of(st, "tps")));
        right.push(kv(t, "在线", s_of(st, "players")));
    } else {
        right.push(empty(t, "服务没在跑时读不到实时指标。"));
    }
    if let Some(w) = page_of(snap, "worlds") {
        right.push(kv(t, "主世界", s_of(w, "level_name")));
        for (i, x) in arr_of(w, "worlds").iter().take(4).enumerate() {
            right.push(item(
                t,
                format!("wd-{i}"),
                s_of(x, "name"),
                format!("{} · {} 个文件", hb(n_of(x, "bytes")), n_of(x, "files")),
                None,
            ));
        }
    }
    page_root(vec![row()
        .w_full()
        .gap(12.0)
        .child(card("inf-detail", t, "实例", "", accent, 404.0, left))
        .child(card("inf-stat", t, "实时 / 世界", "", accent, 404.0, right))])
}

// ---------------------------------------------------------------- 无头场景的演示数据

fn demo_pages() -> HashMap<String, Value> {
    // 想验证"没有显卡时隐藏窗口模式"，把 MCAUTO_CLIENT_GPU 设成 none 即可（只影响演示数据）。
    let demo_gpu = std::env::var("MCAUTO_CLIENT_GPU").map(|v| v == "none").unwrap_or(false);

    /// MCAUTO_CLIENT_GPU=none 时演示"没有显卡"的样子。

    use serde_json::json;
    let mut m: HashMap<String, Value> = HashMap::new();
    m.insert(
        "gpu".to_string(),
        if demo_gpu {
            serde_json::json!({"ok": false, "kind": "none", "reason": "演示：这台机器没有 /dev/dri 也没有显卡驱动"})
        } else {
            serde_json::json!({"ok": true, "kind": "hardware", "name": "NVIDIA GeForce RTX 4070 Ti", "reason": ""})
        },
    );
    m.insert(
        "pack".into(),
        json!({"name": "Cobblemon Official Modpack [Fabric]", "slug": "cobblemon-fabric",
               "installed_version": "1.8.4", "latest_version": "1.8.6", "update_available": true,
               "minecraft": "1.21.1", "loader": "fabric", "loader_version": "0.20.1",
               "downloads": 11600000.0, "follows": 512,
               "description": "The official modpack of the Cobblemon mod, for Fabric! 宝可梦世界，服务端只要装它的那一部分模组。"}),
    );
    m.insert(
        "mods".into(),
        json!({"count": 34, "total_bytes": 189349877.0, "mods": [
            {"name": "Cobblemon", "version": "1.8.4+1.21.1", "size": 139460608.0, "enabled": true},
            {"name": "Fabric API", "version": "0.116.19+1.21.1", "size": 2146304.0, "enabled": true},
            {"name": "Lithium", "version": "0.15.4+mc1.21.1", "size": 1048576.0, "enabled": true},
            {"name": "Krypton", "version": "0.2.8", "size": 412672.0, "enabled": true},
            {"name": "FerriteCore", "version": "7.0.3", "size": 232448.0, "enabled": true},
            {"name": "Clumps", "version": "19.0.0.1", "size": 20480.0, "enabled": true},
            {"name": "ModernFix", "version": "5.24.3+mc1.21.1", "size": 1073152.0, "enabled": true},
            {"name": "Just Enough Items", "version": "19.78.0.460", "size": 5242880.0, "enabled": true}
        ]}),
    );
    m.insert(
        "players".into(),
        json!({"online": 3, "max": 30, "names": ["Steve", "Alex", "Notch"]}),
    );
    m.insert("whitelist".into(), json!({"names": ["Steve", "Alex", "Notch", "Jeb"], "source": "rcon"}));
    m.insert("ops".into(), json!({"names": ["Steve"], "levels": {"Steve": 4}}));
    m.insert(
        "plugins".into(),
        json!({"count": 0, "total_bytes": 0.0, "loader": "fabric", "can_install": false, "plugins": []}),
    );
    m.insert(
        "recommend".into(),
        json!({"group": "整合包", "kind": "mods", "installed_count": 5, "total": 10, "items": [
            {"title": "Concurrent Chunk Management Engine", "installed": false, "downloads": "1200 万"},
            {"title": "ServerCore", "installed": false, "downloads": "640 万"},
            {"title": "FerriteCore", "installed": true, "downloads": "980 万"},
            {"title": "Krypton", "installed": true, "downloads": "760 万"},
            {"title": "Clumps", "installed": true, "downloads": "1400 万"}
        ]}),
    );
    m.insert(
        "tools".into(),
        json!({"dir": "C:/mcauto/servers/cobblemon-fabric", "disk": {"used": 189349877.0, "total": 512110190592.0},
               "sizes": {"mods": 181.0, "backups": 292.0, "libraries": 42.0, "config": 106.0, ".fabric": 143.0,
                          "world": 4.3, "versions": 17.0, "resourcepacks": 1.9, "logs": 0.5},
               "ports": {"game": {"port": 25565, "in_use": true}, "rcon": {"port": 25575, "in_use": true}},
               "crashes": [], "logs": [{"name": "latest.log"}, {"name": "2026-11-30-1.log.gz"}]}),
    );
    m.insert(
        "memory".into(),
        json!({"live": {"heap_used_mb": 518.0, "heap_max_mb": 5120.0, "rss_mb": 5693.0, "mode": "pinned"},
               "advice": [
                   {"title": "堆被钉在 5120 MB（-Xms == -Xmx），内存不会还回系统"},
                   {"title": "堆只用到 10%，配得偏大"}
               ], "balloon": {"present": false, "driver": "", "note": ""}}),
    );
    m.insert(
        "host".into(),
        json!({"alive": true, "uptime_s": 2588, "tick_s": 3.0, "instances": [
            {"name": "cobblemon-fabric", "running": true, "auto_start": true, "next_restart": "2026-12-01 04:00"},
            {"name": "paper-test", "running": true, "auto_start": true, "next_restart": "2026-12-01 04:00"}
        ], "events": []}),
    );
    m.insert(
        "backups".into(),
        json!({"count": 3, "bytes": 306184192.0, "backups": [
            {"name": "cobblemon-fabric-20261130-0540.zip", "size": 101711872.0, "reason": "定时重启 05:40"},
            {"name": "cobblemon-fabric-20261130-0539.zip", "size": 101711872.0, "reason": "自动备份"},
            {"name": "cobblemon-fabric-20261130-0538.zip", "size": 101711872.0, "reason": "自动备份"}
        ]}),
    );
    m.insert(
        "policy".into(),
        json!({"policy": {"auto_start": true, "auto_restart": true, "restart_burst": 3,
                           "keep_backups": 14, "backup_every_hours": 6, "restart_at": ["04:00"]}}),
    );
    m.insert(
        "detail".into(),
        json!({"name": "cobblemon-fabric", "running": true, "pid": 15648, "java": "jdk-21.0.13.1+2",
               "rcon_port": 25575, "created": "2026-11-30 08:37", "updated": "2026-11-30 20:07",
               "path": "C:/Users/Administrator/.mcauto/servers/cobblemon-fabric"}),
    );
    m.insert(
        "props".into(),
        json!({"running": true, "properties": {"motd": "我的世界 · 中文 MOTD ✓", "max-players": "30",
               "online-mode": "true", "server-port": "25565", "difficulty": "easy", "view-distance": "10"}}),
    );
    m.insert(
        "update".into(),
        json!({"current": VERSION, "latest": VERSION, "newer": false,
               "notes": "# mcauto 1.15.0 — 面板有了原生窗口，一键开服用 Rune 重画",
               "url": "https://github.com/woduofen-cloud/mcauto/releases/tag/v1.15.0"}),
    );
    m.insert(
        "search".into(),
        json!({"total": 128, "packs": [
            {"title": "COBBLEVERSE - Pokemon Adventure", "downloads": 1740000.0, "loaders": "fabric", "server_ok": true},
            {"title": "Create+", "downloads": 1550000.0, "loaders": "forge neoforge", "server_ok": true},
            {"title": "Cobblemon Brasil [Mobile]", "downloads": 892600.0, "loaders": "fabric", "server_ok": true},
            {"title": "Optimized fps", "downloads": 750200.0, "loaders": "forge neoforge", "server_ok": true},
            {"title": "Better MC [FABRIC] - BMC2", "downloads": 3800000.0, "loaders": "fabric", "server_ok": true},
            {"title": "Vanilla Perfected", "downloads": 2700000.0, "loaders": "fabric", "server_ok": true}
        ]}),
    );
    m.insert("tasks".into(), json!([]));
    m.insert(
        "stats".into(),
        json!({"running": true, "cpu_percent": 12.0, "rss_mb": 5693.0, "threads": 51.0,
               "uptime_text": "14分27秒", "tps": "20.0", "players": "3 / 30"}),
    );
    m.insert(
        "worlds".into(),
        json!({"level_name": "world", "worlds": [
            {"name": "world", "bytes": 4521984.0, "files": 26},
            {"name": "world_nether", "bytes": 1032192.0, "files": 8},
            {"name": "world_the_end", "bytes": 819200.0, "files": 6}
        ]}),
    );
    m.insert("diagnose".into(), json!({"name": "cobblemon-fabric", "score": 93, "errors": 0, "warns": 1, "infos": 1, "ok": false,
        "items": [
            {"id": "public-ipv4", "level": "warn", "title": "查不到公网 IPv4：外面的人认连不进来",
             "detail": "这台机器在 NAT 后面（或者网络把探测请求吞了）。", "fix": "有云服务器就挂安全组放行；家里开服就用「公网」页的 playit.gg 之类穿透。"},
            {"id": "lan", "level": "info", "title": "内网地址 192.168.1.10:25565（文档模式：跳过自连探测）", "detail": "", "fix": ""}
        ]}));
    m.insert("audit".into(), json!({"lines": 412, "items": [
        {"id": "heap_init_over_max", "level": "error", "title": "堆内存上限小于初始堆，JVM 起不来",
         "sample": "Error occurred during initialization of VM / Initial heap size set to a larger value than the maximum heap size",
         "fixes": ["把堆内存改成合理的值（见 设置 → 实例设置）", "如果 jvm 参数里手写过 -Xmx，命令里已经按堆内存统一处理"]}
    ]}));
    m.insert(
        "balloon".into(),
        json!({
            "virt": {"is_vm": true, "hypervisor": "KVM", "balloon": true,
                     "balloon_name": "virtio_balloon", "title": "KVM · virtio_balloon",
                     "note": "", "howto": ""},
            "steps": [
                {"side": "宿主", "title": "开启动态内存", "detail": "Proxmox / virsh 里把 balloon 调到内存的 80%，留 20% 给回收。", "cmd": ""},
                {"side": "客户机", "title": "降低 JVM 初始堆", "detail": "弹性堆让 JVM 有余地归还闲置内存。", "cmd": "mcauto balloon --apply --instance <服务器名>"},
                {"side": "客户机", "title": "留出可回收余量", "detail": "堆上限压到物理内存的 60%~70%。", "cmd": "mcauto memory"}
            ],
            "why": ""
        }),
    );
    m.insert(
        "datadir".into(),
        json!({"data_dir": "D:\\mcauto", "pointer": "C:\\Users\\Administrator\\.mcauto\\location.json",
               "servers": "D:\\mcauto\\servers", "exists": true}),
    );
    m.insert("gb".into(), json!({"ok": false, "why": "LeGeekbench 是 Linux 脚本（bash + wget + tar），Windows 上没有可用 CLI；这一台请用「跑分」页的自带跑分（一次性世界 2400 实体看 MSPT）。",
        "versions": {}, "running": {"running": false, "version": "", "tail": []},
        "history": [{"version": "6", "single": 2140, "multi": 8750, "url": "https://browser.geekbench.com/v6/cpu/1471", "at": "2026-11-30 22:10"}]}));
    m
}

impl State {
    fn snapshot(&self) -> Shared {
        let guard = self.shared.lock().unwrap_or_else(|e| e.into_inner());
        Shared {
            launch: Launch::default(),
            servers: guard.servers.clone(),
            logs: guard.logs.clone(),
            system: guard.system.clone(),
            error: guard.error.clone(),
            stamp: guard.stamp,
            pending: guard.pending.clone(),
            command: guard.command.clone(),
            stopped_all: guard.stopped_all,
            notice: guard.notice.clone(),
            pages: guard.pages.clone(),
        }
    }

    /// 把"我现在在看第几页、哪个实例"写给后台线程。
    /// 视图里只有 on_press 闭包能拿到 &mut State，所以每次点击都顺手同步一次。
    fn sync_focus(&self) {
        if let Ok(mut f) = self.focus.lock() {
            *f = (self.tab, self.selected);
        }
    }

    fn current(&self) -> Option<Server> {
        let guard = self.shared.lock().unwrap_or_else(|e| e.into_inner());
        guard.servers.get(self.selected).cloned()
    }
}

// ---------------------------------------------------------------- HTTP

/// 极简 GET：只够打本地面板。返回 (状态码, body)。
///
/// 不用 reqwest/ureq 是刻意的——这个 exe 要能在断网的 Server 上编译，
/// 少一个依赖就少一份 C 工具链的麻烦。
fn http_get(path: &str) -> Result<(u16, String), String> {
    let mut stream = TcpStream::connect("127.0.0.1:8413").map_err(|e| format!("连不上面板：{e}"))?;
    let _ = stream.set_read_timeout(Some(Duration::from_secs(8)));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(6)));
    let req = format!("GET {path} HTTP/1.1\r\nHost: 127.0.0.1:8413\r\nConnection: close\r\n\r\n");
    stream.write_all(req.as_bytes()).map_err(|e| e.to_string())?;
    let mut raw = Vec::new();
    stream.read_to_end(&mut raw).map_err(|e| e.to_string())?;
    parse_response(&raw)
}

fn http_post_json(path: &str, body: &str) -> Result<(u16, String), String> {
    http_post_json_timeout(path, body, 180)
}

/// 同 `http_post_json`，但能指定超时。关窗时用短超时，别让人对着关不掉的窗口发呆。
fn http_post_json_timeout(path: &str, body: &str, secs: u64) -> Result<(u16, String), String> {
    let mut stream = TcpStream::connect("127.0.0.1:8413").map_err(|e| format!("连不上面板：{e}"))?;
    let _ = stream.set_read_timeout(Some(Duration::from_secs(secs)));
    let balloon_header = if path == "/api/memory/balloon/driver" { "X-Mcauto-Balloon: 1\r\n" } else { "" };
    let req = format!(
        "POST {path} HTTP/1.1\r\nHost: 127.0.0.1:8413\r\nContent-Type: application/json\r\n{balloon_header}Content-Length: {}\r\nConnection: close\r\n\r\n{body}",
        body.len()
    );
    stream.write_all(req.as_bytes()).map_err(|e| e.to_string())?;
    let mut raw = Vec::new();
    stream.read_to_end(&mut raw).map_err(|e| e.to_string())?;
    parse_response(&raw)
}

fn http_post(path: &str) -> Result<(u16, String), String> {
    let mut stream = TcpStream::connect("127.0.0.1:8413").map_err(|e| format!("连不上面板：{e}"))?;
    let _ = stream.set_read_timeout(Some(Duration::from_secs(8)));
    let req = format!(
        "POST {path} HTTP/1.1\r\nHost: 127.0.0.1:8413\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
    );
    stream.write_all(req.as_bytes()).map_err(|e| e.to_string())?;
    let mut raw = Vec::new();
    stream.read_to_end(&mut raw).map_err(|e| e.to_string())?;
    parse_response(&raw)
}

fn parse_response(raw: &[u8]) -> Result<(u16, String), String> {
    let split = raw
        .windows(4)
        .position(|w| w == b"\r\n\r\n")
        .ok_or_else(|| "响应头没读完".to_string())?;
    let head = String::from_utf8_lossy(&raw[..split]).to_string();
    let body = raw[split + 4..].to_vec();
    let code = head
        .split_whitespace()
        .nth(1)
        .and_then(|s| s.parse::<u16>().ok())
        .ok_or_else(|| "响应状态行看不懂".to_string())?;
    let chunked = head.to_ascii_lowercase().contains("transfer-encoding: chunked");
    let body = if chunked { dechunk(&body) } else { body };
    Ok((code, String::from_utf8_lossy(&body).to_string()))
}

fn dechunk(body: &[u8]) -> Vec<u8> {
    let mut out = Vec::new();
    let mut rest = body;
    while let Some(pos) = rest.windows(2).position(|w| w == b"\r\n") {
        let size_line = String::from_utf8_lossy(&rest[..pos]).to_string();
        let size = usize::from_str_radix(size_line.trim().split(';').next().unwrap_or("0"), 16)
            .unwrap_or(0);
        if size == 0 {
            break;
        }
        let start = pos + 2;
        let end = (start + size).min(rest.len());
        out.extend_from_slice(&rest[start..end]);
        rest = &rest[(end + 2).min(rest.len())..];
    }
    out
}

// ---------------------------------------------------------------- 轮询

fn spawn_pollers(state: Arc<Mutex<Shared>>, waker: Waker, initial_selected: Arc<Mutex<usize>>) {
    // 列表 + 系统指标
    {
        let shared = Arc::clone(&state);
        let waker = waker.clone();
        thread::spawn(move || {
            let mut last_system = Instant::now() - Duration::from_secs(60);
            loop {
                let mut changed = false;
                match http_get("/api/instances") {
                    Ok((200, body)) => match serde_json::from_str::<serde_json::Value>(&body) {
                        Ok(v) => {
                            let list = parse_servers(&v);
                            trace(&format!("instances: {} 个", list.len()));
                            let mut guard = shared.lock().unwrap_or_else(|e| e.into_inner());
                            guard.servers = list;
                            guard.error = None;
                            guard.stamp += 1;
                            changed = true;
                        }
                        Err(err) => {
                            let mut guard = shared.lock().unwrap_or_else(|e| e.into_inner());
                            guard.error = Some(format!("面板返回的数据看不懂：{err}"));
                            guard.stamp += 1;
                        }
                    },
                    Ok((code, _)) => {
                        let mut guard = shared.lock().unwrap_or_else(|e| e.into_inner());
                        guard.error = Some(format!("面板回了 HTTP {code}"));
                        guard.stamp += 1;
                    }
                    Err(err) => {
                        let mut guard = shared.lock().unwrap_or_else(|e| e.into_inner());
                        guard.error = Some(err);
                        guard.stamp += 1;
                    }
                }
                if last_system.elapsed() > Duration::from_secs(3) {
                    last_system = Instant::now();
                    if let Ok((200, body)) = http_get("/api/system")
                        && let Ok(v) = serde_json::from_str::<serde_json::Value>(&body)
                    {
                        let mut guard = shared.lock().unwrap_or_else(|e| e.into_inner());
                        guard.system = parse_system(&v);
                        changed = true;
                    }
                }
                if changed {
                    waker();
                }
                thread::sleep(POLL_LIST);
            }
        });
    }
    // 日志尾巴（跟着当前选中的服务器走）
    {
        let shared = Arc::clone(&state);
        let waker = waker.clone();
        thread::spawn(move || loop {
            let name = {
                let guard = shared.lock().unwrap_or_else(|e| e.into_inner());
                guard.servers.get(*initial_selected.lock().unwrap_or_else(|e| e.into_inner())).map(|s| s.name.clone())
            };
            if let Some(name) = name {
                let path = format!("/api/instances/{name}/logs?tail={TAIL_LINES}");
                if let Ok((200, body)) = http_get(&path)
                    && let Ok(v) = serde_json::from_str::<serde_json::Value>(&body)
                {
                    // 后端两种回法：老接口给 "lines" 数组，`?tail=N` 只给整段 "text"。
                    // 两个都认——只认 lines 的版本在面板升级后会把控制台变成永远空白。
                    let new_logs = match v.get("lines").and_then(|l| l.as_array()) {
                        Some(arr) => arr
                            .iter()
                            .filter_map(|x| x.as_str().map(str::to_string))
                            .collect::<Vec<_>>(),
                        None => v
                            .get("text")
                            .and_then(|x| x.as_str())
                            .map(|s| s.lines().map(str::to_string).collect::<Vec<_>>())
                            .unwrap_or_default(),
                    };
                    let mut guard = shared.lock().unwrap_or_else(|e| e.into_inner());
                    trace(&format!("logs: {} 行", new_logs.len()));
                    if guard.logs != new_logs {
                        guard.logs = new_logs;
                        guard.stamp += 1;
                        drop(guard);
                        waker.clone()();
                    }
                }
            }
            thread::sleep(POLL_LOGS);
        });
    }
    // 待执行动作
    {
        let shared = Arc::clone(&state);
        let waker = waker.clone();
        thread::spawn(move || loop {
            let job = {
                let mut guard = shared.lock().unwrap_or_else(|e| e.into_inner());
                guard.pending.take()
            };
            if let Some((name, action)) = job {
                let path = format!("/api/instances/{name}/{}", action.path());
                let message = match http_post(&path) {
                    Ok((200 | 202, _)) => format!("{} · {} 已发出", name, action.verb()),
                    Ok((code, body)) => {
                        let detail = serde_json::from_str::<serde_json::Value>(&body)
                            .ok()
                            .and_then(|v| v.get("detail").and_then(|d| d.as_str()).map(str::to_string))
                            .unwrap_or_else(|| format!("HTTP {code}"));
                        format!("{} {} 失败：{}", name, action.verb(), detail)
                    }
                    Err(err) => format!("{} {} 失败：{}", name, action.verb(), err),
                };
                let mut guard = shared.lock().unwrap_or_else(|e| e.into_inner());
                guard.notice = Some(message);
                guard.stamp += 1;
                drop(guard);
                waker();
            }
            thread::sleep(Duration::from_millis(120));
        });
    }
}

fn spawn_commands(state: Arc<Mutex<Shared>>, waker: Waker) {
    let _ = thread::Builder::new().name("mcauto-cmd".into()).spawn(move || loop {
        let job = {
            let mut guard = state.lock().unwrap_or_else(|e| e.into_inner());
            guard.command.take()
        };
        if let Some((path, body, label)) = job {
            let message = match http_post_json(&path, &body) {
                Ok((code, text)) if code == 200 || code == 202 => {
                    // 面板回的是 JSON；能抠出 detail/提示就带出来，抠不到就说成功
                    let parsed: Option<serde_json::Value> = serde_json::from_str(&text).ok();
                    let human = parsed
                        .as_ref()
                        .and_then(|v| v.get("detail").and_then(|d| d.as_str()).map(str::to_string))
                        .unwrap_or_default();
                    if human.is_empty() {
                        format!("{label}：已执行")
                    } else {
                        format!("{label}：{human}")
                    }
                }
                Ok((code, text)) => {
                    let parsed: Option<serde_json::Value> = serde_json::from_str(&text).ok();
                    let detail = parsed
                        .as_ref()
                        .and_then(|v| v.get("detail").and_then(|d| d.as_str()).map(str::to_string))
                        .unwrap_or_else(|| format!("HTTP {code}"));
                    format!("{label}失败：{detail}")
                }
                Err(err) => format!("{label}失败：{err}"),
            };
            let mut guard = state.lock().unwrap_or_else(|e| e.into_inner());
            guard.notice = Some(message);
            guard.stopped_all = path.contains("stop-all") || (guard.stopped_all && !path.contains("resume"));
            guard.stamp += 1;
            drop(guard);
            waker();
        }
        thread::sleep(Duration::from_millis(120));
    });
}

fn parse_servers(v: &serde_json::Value) -> Vec<Server> {
    let mut out = Vec::new();
    if let Some(items) = v.as_array() {
        for item in items {
            out.push(Server {
                name: str_of(item, "name"),
                loaders: str_of(item, "loaders"),
                minecraft: str_of(item, "minecraft"),
                memory: str_of(item, "memory"),
                port: item.get("port").and_then(|p| p.as_u64()).unwrap_or(0) as u16,
                running: item.get("running").and_then(|r| r.as_bool()).unwrap_or(false),
                pid: item.get("pid").and_then(|p| p.as_u64()).map(|p| p as u32),
            });
        }
    }
    out
}

fn parse_system(v: &serde_json::Value) -> System {
    let disk = v.get("disk");
    System {
        cpu_percent: v.get("cpu_percent").and_then(|c| c.as_f64()),
        cpu_count: v.get("cpu_count").and_then(|c| c.as_u64()).unwrap_or(0) as u32,
        mem_used_mb: v.get("mem_used_mb").and_then(|c| c.as_f64()).unwrap_or(0.0),
        mem_total_mb: v.get("mem_total_mb").and_then(|c| c.as_f64()).unwrap_or(0.0),
        disk_free_gb: disk
            .and_then(|d| d.get("free"))
            .and_then(|f| f.as_f64())
            .map(|f| f / 1024.0 / 1024.0 / 1024.0)
            .unwrap_or(0.0),
        disk_total_gb: disk
            .and_then(|d| d.get("total"))
            .and_then(|f| f.as_f64())
            .map(|f| f / 1024.0 / 1024.0 / 1024.0)
            .unwrap_or(0.0),
        host: str_of(v, "host"),
    }
}

/// 排查用：MCAUTO_CLIENT_TRACE=1 时把每次轮询的结果打到 stderr。
/// 界面被 Rune 接管以后，光看窗口分不清"没数据"和"没连上"。
fn trace(message: &str) {
    if std::env::var_os("MCAUTO_CLIENT_TRACE").is_some() {
        eprintln!("[client] {message}");
    }
}

fn str_of(v: &serde_json::Value, key: &str) -> String {
    v.get(key).and_then(|x| x.as_str()).unwrap_or("").to_string()
}

// ---------------------------------------------------------------- 绘制

fn chip(label: &'static str, primary: bool, t: &tok::Theme, accent: Color) -> El {
    // 苹果那种按键：底是半透明白（0.06 / 0.16），1px 极淡描边，连续圆角，
    // 一层几乎看不见的接触阴影；强调色只染文字，不铺满整块——
    // 一整块高饱和会把页面的视觉重心全抢走。
    row()
        .role("button")
        .label(label)
        .focusable(true)
        .h(28.0)
        .px(13.0)
        .radius(10.0)
        .continuous_corners()
        .center()
        // 按键做成一小片液体金属：窄带交替反光 + 亮边，看起来有厚度又不抢戏
        .linear_gradient(
            1.45,
            if primary {
                metal_stops(Metal::Chrome, 0.42)
            } else {
                metal_stops(Metal::Gunmetal, 0.24)
            },
        )
        .border(
            1.0,
            if primary {
                accent.alpha(0.45)
            } else {
                Color::WHITE.alpha(0.10)
            },
        )
        .shadow(0.0, 6.0, Color::BLACK.alpha(0.28))
        .child(
            text(label)
                .font(TextStyle::new(12.5, 560.0))
                .color(if primary { accent } else { t.text.alpha(0.9) }),
        )
}

fn status_dot(running: bool, t: &tok::Theme) -> El {
    let colour = if running { Color { r: 0.20, g: 0.78, b: 0.45, a: 1.0 } } else { t.text_secondary.alpha(0.5) };
    el().size(7.0, 7.0).radius(3.5).fill(colour)
}


// ---------------------------------------------------------------- 配色

/// 一套配色。刻意把"底色 / 玻璃 / 金属 / 强调"分开：高级感不靠高饱和，
/// 靠层次——底色很暗、玻璃很淡、金属只出现在一两条细线上。
#[derive(Clone, Copy)]
struct Pal {
    name: &'static str,
    bg_top: Color,
    bg_bottom: Color,
    glass: Color,
    accent: Color,
    accent2: Color,
    /// 金属渐变的三段：暗端 → 高光 → 亮端
    metal: [Color; 3],
}

/// Rune 的 `Color` 是**线性** sRGB（`rune-core/src/color.rs` 第一行就写着
/// "Colour in linear sRGB"），所以设计稿上的 `#0C0D10` 不能直接 `/255` 丢进去——
/// 0.047 会被当成线性值，显示时再编码一次，整块界面就漂白成中灰。
/// 这里做一次 sRGB→线性 的精确解码。
fn srgb_to_linear(v: u8) -> f32 {
    let s = v as f32 / 255.0;
    if s <= 0.04045 {
        s / 12.92
    } else {
        ((s + 0.055) / 1.055).powf(2.4)
    }
}

fn c(r: u8, g: u8, b: u8, a: f32) -> Color {
    Color {
        r: srgb_to_linear(r),
        g: srgb_to_linear(g),
        b: srgb_to_linear(b),
        a,
    }
}

/// 六套配色。名字可以在 `MCAUTO_CLIENT_PALETTE` 里选，也可以截图时用 `--scene` 前缀指定。
fn palettes() -> [Pal; 6] {
    [
        Pal {
            name: "镜面",
            bg_top: c(0x0C, 0x0D, 0x10, 1.0),
            bg_bottom: c(0x05, 0x06, 0x0A, 1.0),
            glass: Color::WHITE.alpha(0.045),
            accent: c(0xC9, 0xD3, 0xE0, 1.0),
            accent2: c(0x7E, 0x8C, 0xA3, 1.0),
            metal: [
                c(0x5A, 0x64, 0x72, 1.0),
                c(0xED, 0xF2, 0xF8, 1.0),
                c(0x80, 0x8C, 0x9E, 1.0),
            ],
        },
        Pal {
            name: "极光",
            bg_top: c(0x0A, 0x0B, 0x14, 1.0),
            bg_bottom: c(0x06, 0x07, 0x10, 1.0),
            glass: Color::WHITE.alpha(0.045),
            accent: c(0xA7, 0x8B, 0xFA, 1.0),
            accent2: c(0x22, 0xD3, 0xEE, 1.0),
            metal: [
                c(0x7C, 0x5C, 0xFF, 1.0),
                c(0xC4, 0xB5, 0xFD, 1.0),
                c(0x22, 0xD3, 0xEE, 1.0),
            ],
        },
        Pal {
            name: "樱雾",
            bg_top: c(0x12, 0x0B, 0x12, 1.0),
            bg_bottom: c(0x0A, 0x07, 0x0C, 1.0),
            glass: Color::WHITE.alpha(0.05),
            accent: c(0xF9, 0xA8, 0xD4, 1.0),
            accent2: c(0xFD, 0xBA, 0x74, 1.0),
            metal: [
                c(0xB0, 0x6A, 0x8E, 1.0),
                c(0xFF, 0xD9, 0xEC, 1.0),
                c(0xF4, 0xA7, 0xC3, 1.0),
            ],
        },
        Pal {
            name: "森野",
            bg_top: c(0x08, 0x12, 0x0E, 1.0),
            bg_bottom: c(0x05, 0x0A, 0x08, 1.0),
            glass: Color::WHITE.alpha(0.045),
            accent: c(0x6E, 0xE7, 0xB7, 1.0),
            accent2: c(0xA3, 0xE6, 0x35, 1.0),
            metal: [
                c(0x2F, 0x7D, 0x5C, 1.0),
                c(0xC7, 0xF9, 0xDC, 1.0),
                c(0x7B, 0xC4, 0x7F, 1.0),
            ],
        },
        Pal {
            name: "琥珀",
            bg_top: c(0x12, 0x0D, 0x07, 1.0),
            bg_bottom: c(0x0A, 0x07, 0x04, 1.0),
            glass: Color::WHITE.alpha(0.05),
            accent: c(0xF5, 0xB0, 0x4B, 1.0),
            accent2: c(0xF9, 0x73, 0x16, 1.0),
            metal: [
                c(0x8A, 0x5A, 0x22, 1.0),
                c(0xFF, 0xE0, 0xA3, 1.0),
                c(0xE0, 0x8B, 0x2E, 1.0),
            ],
        },
        Pal {
            name: "石墨",
            bg_top: c(0x0E, 0x0E, 0x11, 1.0),
            bg_bottom: c(0x08, 0x08, 0x0A, 1.0),
            glass: Color::WHITE.alpha(0.04),
            accent: c(0x94, 0xA3, 0xB8, 1.0),
            accent2: c(0x64, 0x74, 0x8B, 1.0),
            metal: [
                c(0x3F, 0x46, 0x50, 1.0),
                c(0xB9, 0xC2, 0xCE, 1.0),
                c(0x6B, 0x74, 0x80, 1.0),
            ],
        },
    ]
}

/// 当前配色索引（0 镜面 / 1 极光 / 2 樱雾 / 3 森野 / 4 琥珀 / 5 石墨）。
/// 用全局原子量而不是塞进 State：`pal()` 被几十处调用，改签名牵动面太大。
static PAL_ID: std::sync::atomic::AtomicUsize = std::sync::atomic::AtomicUsize::new(1);

fn pal() -> Pal {
    let all = palettes();
    if let Ok(want) = std::env::var("MCAUTO_CLIENT_PALETTE") {
        if let Some(p) = all.iter().find(|p| p.name == want || want.contains(p.name)) {
            return *p;
        }
    }
    let idx = PAL_ID.load(std::sync::atomic::Ordering::Relaxed).min(all.len() - 1);
    all[idx]
}


/// 金属渐变：暗 → 高光 → 亮。角度 0 = 从上到下，`std::f32::consts::PI / 2` = 从左到右。
fn metal_h(pal: &Pal) -> [(f32, Color); 3] {
    [(0.0, pal.metal[0]), (0.5, pal.metal[1]), (1.0, pal.metal[2])]
}

#[allow(dead_code)]
/// 一块"镜面玻璃"：半透明底 + 1px 极淡描边 + 连续圆角 + 真模糊 + 分层投影。
fn glass_sheet(pal: &Pal, radius: f32, blur: f32) -> El {
    el()
        .radius(radius)
        .continuous_corners()
        .clip_rounded(radius)
        .fill(Color::WHITE.alpha(0.018))
        .border(1.0, Color::WHITE.alpha(0.07))
        .backdrop_blur(blur)
        .box_shadow(Shadow::core_animation(0.0, 1.0, 2.0, Color::BLACK.alpha(0.35)))
        .box_shadow(Shadow::core_animation(0.0, 12.0, 24.0, Color::BLACK.alpha(0.30)))
}

/// 侧边栏：默认收成一条 10pt 的发丝边，鼠标压上去整块展开。
/// 这样做不是"炫技"——服务器一多，列表会吃掉主区域的宽度，而真正天天看的是控制台。
fn sidebar(s: &State, snap: &Shared, t: &tok::Theme, accent: Color, pal: &Pal) -> El {
    if !s.side_open {
        // 收起态：一条很窄的玻璃边 + 一个大箭头（鼠标碰上去就展开）。
        // 注意它是"盖"在内容上的抽屉，不参与排版，所以收起/展开都不会让主页面缩放。
        return col()
            .key("side-edge")
            .w(22.0)
            .h_full()
            .center()
            .fill(Color::WHITE.alpha(0.012))
            .backdrop_blur(48.0)
            .on_hover_change(|st: &mut State, over, _tx| {
                if over {
                    st.side_open = true;
                }
            })
            .on_press(|st: &mut State| st.side_open = true)
            // 一个明显能点的"抓手"：玻璃胶囊 + 大箭头，垂直居中
            .child(
                el()
                    .key("side-handle")
                    .w(18.0)
                    .h(56.0)
                    .radius(9.0)
                    .center()
                    .fill(Color::WHITE.alpha(0.10))
                    .border(1.0, Color::WHITE.alpha(0.16))
                    .child(
                        text("\u{203a}")
                            .font(TextStyle::new(22.0, 700.0))
                            .color(Color::WHITE.alpha(0.92)),
                    ),
            );
    }
    sidebar_inner(s, snap, t, accent, pal).on_hover_change(|st: &mut State, over, _tx| {
        if !over {
            st.side_open = false;
        }
    })
}

fn sidebar_inner(s: &State, snap: &Shared, t: &tok::Theme, accent: Color, pal: &Pal) -> El {
    let mut list = col().key("servers").w_full().gap(2.0);
    for (index, server) in snap.servers.iter().enumerate() {
        let on = index == s.selected;
        let initial = server.name.chars().next().unwrap_or('?').to_uppercase().to_string();
        let meta = if server.loaders.is_empty() {
            server.minecraft.clone()
        } else {
            format!("{} · {}", server.loaders, server.minecraft)
        };
        list = list.child(
            row()
                .key(format!("server-{index}"))
                .role("button")
                .label(server.name.clone())
                .focusable(true)
                .w_full()
                .h(ROW_H)
                .px(tok::radius::MD)
                .gap(tok::radius::MD)
                .radius(tok::radius::SM)
                .center_y()
                .fill(if on { accent.alpha(0.16) } else { Color::TRANSPARENT })
                .child(
                    el()
                        .size(26.0, 26.0)
                        .radius(tok::radius::SM)
                        .center()
                        .fill(if on { accent.alpha(0.9) } else { t.control_off })
                        .child(
                            text(initial)
                                .font(type_::LABEL)
                                .color(if on { Color::WHITE } else { t.text_secondary }),
                        ),
                )
                .child(
                    col()
                        .grow(1.0)
                        // 不加 shrink 的话，名字/副标题一长（paper 1.21.11-132 · 1.21.11 · 5G）
                        // 就把这一列撑到超出侧栏，右侧的状态点被挤出可视区，看着就像「没对齐」。
                        .shrink()
                        .gap(1.0)
                        .child(
                            text(server.name.clone())
                                .font(type_::TITLE)
                                .color(if on { t.text } else { t.text })
                                .truncate(),
                        )
                        .child(
                            text(format!("{meta} · {}", server.memory))
                                .font(type_::LABEL)
                                .color(t.text_secondary)
                                .truncate(),
                        ),
                )
                .child(
                    // 状态点固定槽位：行内其它内容再长也不挪它，于是所有行的点在一条竖线上。
                    el()
                        .w(8.0)
                        .h(ROW_H)
                        .center()
                        .child(status_dot(server.running, t)),
                )
                .on_press(move |st: &mut State| {
                    st.selected = index;
                    if let Ok(mut sel) = st.selected_shared().lock() {
                        *sel = index;
                    }
                    st.sync_focus();
                }),
        );
    }

    let sys = &snap.system;
    let cpu = match sys.cpu_percent {
        Some(p) => format!("{p:.0}%"),
        None => "—".to_string(),
    };
    let mem = if sys.mem_total_mb > 0.0 {
        format!("{:.1} / {:.0} GB", sys.mem_used_mb / 1024.0, sys.mem_total_mb / 1024.0)
    } else {
        "—".to_string()
    };
    let disk = if sys.disk_total_gb > 0.0 {
        format!("{:.0} / {:.0} GB", sys.disk_free_gb, sys.disk_total_gb)
    } else {
        "—".to_string()
    };

    col()
        .key("sidebar")
        .w(SIDEBAR_W)
        .h_full()
        .padding(tok::space::S3)
        .gap(tok::space::S3)
        .fill(Color::WHITE.alpha(0.010))
        .backdrop_blur(44.0)
        .child(
            row()
                .w_full()
                .gap(tok::radius::MD)
                .center_y()
                .child(el().size(22.0, 22.0).radius(6.0).fill(accent).center().child(
                    text("m").font(type_::TITLE).color(Color::WHITE),
                ))
                .child(
                    col()
                        .gap(0.0)
                        .child(text("mcauto").font(TextStyle::new(13.0, 700.0)).color(t.text))
                        .child(
                            text("Minecraft 服务端自动化")
                                .font(type_::LABEL)
                                .color(t.text_secondary),
                        ),
                )
                .child(el().grow(1.0))
                .child(
                    el()
                        .key("side-collapse")
                        .role("button")
                        .label("收起左侧栏")
                        .size(26.0, 26.0)
                        .radius(9.0)
                        .center()
                        .fill(Color::WHITE.alpha(0.06))
                        .border(1.0, Color::WHITE.alpha(0.10))
                        .on_press(|st: &mut State| st.side_open = false)
                        .child(
                            text("\u{2039}")
                                .font(TextStyle::new(17.0, 700.0))
                                .color(t.text_secondary),
                        ),
                ),
        )
        .child(
            // 参考 Rune 官方示例：主操作也不该是一块高饱和色块，用"图标染一点色 + 文字正常色"
            // 就够了，否则整页的视觉重心会被一个次要按钮抢走。
            row()
                .key("new-server")
                .role("button")
                .label("新建服务器")
                .focusable(true)
                .w_full()
                .h(34.0)
                .px(tok::radius::MD)
                .gap(tok::radius::MD)
                .center_y()
                .radius(tok::radius::SM)
                .on_press(|s: &mut State| {
                    // 「新建服务器」= 打开那个跑开服流程的覆盖层，和启动时看到的是同一个。
                    let mut g = s.shared.lock().unwrap_or_else(|e| e.into_inner());
                    g.launch.open = true;
                    g.launch.requested = None;
                    g.stamp += 1;
                })
                .child(
                    el()
                        .size(20.0, 20.0)
                        .radius(6.0)
                        .center()
                        .fill(accent.alpha(0.18))
                        .child(text("+").font(type_::LABEL).color(accent)),
                )
                .child(text("新建服务器").font(type_::LABEL).color(t.text)),
        )
        .child(el().h(1.0).w_full().fill(t.separator))
        .child(
            row()
                .w_full()
                .px(tok::radius::MD)
                .center_y()
                .child(
                    text(format!("服务器 · {}", snap.servers.len()))
                        .font(type_::SECTION)
                        .color(t.text_secondary.alpha(0.85)),
                ),
        )
        .child(if snap.servers.is_empty() { empty_servers(t) } else { list })
        .child(spacer())
        .child(el().h(1.0).w_full().fill(t.separator))
        .child(
            col()
                .w_full()
                .gap(3.0)
                .child(meta_line("CPU", &cpu, sys.cpu_count, t))
                .child(meta_line("内存", &mem, 0, t))
                .child(meta_line("磁盘", &disk, 0, t)),
        )
        .child(
            text(format!("v{VERSION} · {}", if sys.host.is_empty() { "本机" } else { &sys.host }))
                .font(type_::LABEL)
                .color(t.text_secondary.alpha(0.7)),
        )
}

fn meta_line(label: &'static str, value: &str, cores: u32, t: &tok::Theme) -> El {
    let mut right = value.to_string();
    if cores > 0 {
        right = format!("{value} · {cores} 线程");
    }
    row()
        .w_full()
        .gap(tok::radius::SM)
        .center_y()
        .child(text(label).font(type_::LABEL).color(t.text_secondary))
        .child(spacer())
        .child(text(right).font(type_::MONO_CAPTION.mono()).color(t.text_secondary))
}

fn empty_servers(t: &tok::Theme) -> El {
    col()
        .w_full()
        .padding(tok::space::S3)
        .gap(4.0)
        .child(text("还没有服务器").font(type_::BODY).color(t.text_secondary))
        .child(
            text("点上面的「新建服务器」，可以装整合包，也可以开纯净端。")
                .font(type_::LABEL)
                .color(t.text_secondary.alpha(0.8))
                .wrap(),
        )
}

fn topbar(server: Option<&Server>, snap: &Shared, t: &tok::Theme, accent: Color) -> El {
    let (name, pill, pill_color) = match server {
        Some(s) if s.running => (
            s.name.clone(),
            "运行中".to_string(),
            Color { r: 0.20, g: 0.78, b: 0.45, a: 1.0 },
        ),
        Some(s) => (s.name.clone(), "已停止".to_string(), t.text_secondary),
        None => ("未选择服务器".to_string(), "—".to_string(), t.text_secondary),
    };
    let meta = match server {
        Some(s) => format!(
            "{} · MC {} · {} · PID {}",
            s.loaders,
            s.minecraft,
            s.memory,
            s.pid.map(|p| p.to_string()).unwrap_or_else(|| "—".into())
        ),
        None => "从左边选一个服务器，或者新建一个".to_string(),
    };
    let running = server.map(|s| s.running).unwrap_or(false);
    let has = server.is_some();

    let mut right = row().gap(tok::radius::MD).center_y();
    // 全局动作：跟"有没有选中服务器"无关，所以先挂上
    right = right.child(if snap.stopped_all {
        chip("恢复托管", false, t, accent)
            .on_press(|st: &mut State| st.queue_cmd("/api/resume", "{}", "恢复托管"))
    } else {
        chip("全部停止", false, t, accent).on_press(|st: &mut State| {
            st.queue_cmd("/api/stop-all", r#"{"force":true}"#, "全部停止")
        })
    });
    if has {
        right = right.child(
            chip(if running { "停止" } else { "启动" }, !running, t, accent).on_press(move |st: &mut State| {
                st.queue_action(if running { Action::Stop } else { Action::Start });
            }),
        );
        right = right
            .child(chip("重启", false, t, accent).on_press(|st: &mut State| st.queue_action(Action::Restart)));
    }

    row()
        .key("topbar")
        .w_full()
        .h(TOPBAR_H)
        .px(tok::space::S3)
        .gap(tok::space::S3)
        .center_y()
        .child(
            col()
                .grow(1.0)
                .gap(2.0)
                .child(
                    row()
                        .gap(tok::radius::MD)
                        .center_y()
                        .child(text(name).font(TextStyle::new(15.0, 700.0)).color(t.text))
                        .child(
                            row()
                                .h(20.0)
                                .px(8.0)
                                .radius(10.0)
                                .center()
                                .gap(5.0)
                                .fill(pill_color.alpha(0.14))
                                .child(status_dot(running, t))
                                .child(text(pill).font(type_::LABEL).color(pill_color)),
                        ),
                )
                .child(text(meta).font(type_::LABEL).color(t.text_secondary).truncate()),
        )
        .child(right)
        .child(
            if let Some(note) = &snap.notice {
                text(note.clone()).font(type_::LABEL).color(t.text_secondary)
            } else {
                text("").font(type_::LABEL)
            },
        )
}

#[allow(dead_code)]
fn tabs(s: &State, t: &tok::Theme, accent: Color) -> El {
    let mut bar = row().key("tabs").w_full().h(TABS_H).px(tok::space::S3).gap(tok::space::S6).center_y();
    for (index, (_, label)) in TABS.iter().enumerate() {
        let on = index == s.tab;
        bar = bar.child(
            col()
                .key(format!("tab-{index}"))
                .role("tab")
                .label(*label)
                .focusable(true)
                .gap(0.0)
                .h(TABS_H)
                .center()
                .child(
                    text(*label)
                        .font(if on { type_::TITLE } else { type_::BODY })
                        .color(if on { t.text } else { t.text_secondary }),
                )
                .child(if on { el().h(2.0).w_full().fill(accent) } else { el().h(2.0) })
                .on_press(move |st: &mut State| {
                    st.tab = index;
                    st.sync_focus();
                }),
        );
    }
    bar
}

fn log_line_text(raw: &str) -> (&str, String, bool) {
    // `[20:14:17] [Server thread/INFO]: xxx` —— 把时间戳和级别拆出来，正文单独上色，
    // 这样一眼能扫到 WARN/ERROR，而不用逐字读。
    let mut level = "INFO";
    let mut body = raw;
    let mut time = "";
    if let Some(close) = raw.find(']') {
        if raw.starts_with('[') {
            time = &raw[1..close];
            let rest = raw[close + 1..].trim_start();
            if let Some(after) = rest.strip_prefix('[')
                && let Some(end) = after.find(']')
            {
                let tag = &after[..end];
                if let Some(slash) = tag.rfind('/') {
                    level = tag[slash + 1..].trim();
                }
                // 原文是 [Server thread/INFO]: xxx，冒号要摘掉，否则每行都多一个冒号
                body = after[end + 1..].trim_start().trim_start_matches(':').trim_start();
            } else {
                body = rest;
            }
        }
    }
    (level, format!("{time}  {body}"), time.is_empty())
}

fn console(snap: &Shared, t: &tok::Theme) -> El {
    let mut box_ = col().key("console").w_full().grow(1.0).gap(0.0).padding(tok::space::S3).min_h(0.0);
    if snap.logs.is_empty() {
        box_ = box_.child(
            text(if snap.error.is_some() {
                "面板还没起来，或者这个服务器还没有日志。"
            } else {
                "这个服务器还没有输出。启动之后这里会实时滚。"
            })
            .font(type_::BODY)
            .color(t.text_secondary),
        );
        return box_;
    }
    let start = snap.logs.len().saturating_sub(SHOWN_LINES);
    for raw in &snap.logs[start..] {
        let (level, line, _) = log_line_text(raw);
        let colour = match level {
            "WARN" => Color { r: 0.95, g: 0.72, b: 0.30, a: 1.0 },
            "ERROR" | "FATAL" => Color { r: 0.96, g: 0.42, b: 0.42, a: 1.0 },
            _ => t.text_secondary,
        };
        box_ = box_.child(
            text(line)
                .font(type_::MONO_CAPTION.mono())
                .color(colour)
                .truncate()
                .h(17.0),
        );
    }
    box_
}

fn placeholder(name: &str, t: &tok::Theme) -> El {
    col()
        .key(format!("todo-{name}"))
        .grow(1.0)
        .w_full()
        .center()
        .gap(tok::radius::MD)
        .child(text(name).font(TextStyle::new(15.0, 600.0)).color(t.text))
        .child(
            text("这一页还在搬。控制台先通了，其余页签按「控制台 → 服务器列表 → 设置/工具」的顺序逐页移。")
                .font(type_::BODY)
                .color(t.text_secondary),
        )
}

fn statusbar(server: Option<&Server>, snap: &Shared, t: &tok::Theme) -> El {
    let port = server.map(|s| s.port.to_string()).unwrap_or_else(|| "—".into());
    let pid = server
        .and_then(|s| s.pid)
        .map(|p| p.to_string())
        .unwrap_or_else(|| "—".into());
    let mem = server.map(|s| s.memory.clone()).unwrap_or_else(|| "—".into());
    let err = snap.error.clone().unwrap_or_default();
    row()
        .key("statusbar")
        .w_full()
        .h(30.0)
        .px(tok::space::S3)
        .gap(tok::space::S6)
        .center_y()
        .fill(t.card)
        .child(text(format!("端口 {port}")).font(type_::LABEL).color(t.text_secondary))
        .child(text(format!("PID {pid}")).font(type_::LABEL).color(t.text_secondary))
        .child(text(format!("堆 {mem}")).font(type_::LABEL).color(t.text_secondary))
        .child(spacer())
        .child(
            text(if err.is_empty() { format!("{} 行日志", snap.logs.len()) } else { err })
                .font(type_::LABEL)
                .color(if snap.error.is_some() { Color { r: 0.96, g: 0.42, b: 0.42, a: 1.0 } } else { t.text_secondary }),
        )
}


/// 右侧刻度栏。每一行左边一根"刻度"：选中是强调色、未选中是很淡的白线，
/// 选中的行后面再加一层 6% 的白——这就是那种"仪表盘刻度"的感觉，不靠图标。

/// 液体金属的四种合金：铬 / 金 / 玫瑰金 / 炮铜。
/// 每套都是"亮—暗—亮"交替的窄色带，靠这个交错模拟金属反光面，
/// 而不是靠一张贴图（这个 exe 不带任何图片资源）。
#[derive(Clone, Copy)]
enum Metal {
    Chrome,
    Gold,
    Rose,
    Gunmetal,
}

fn metal_stops(kind: Metal, k: f32) -> Vec<(f32, Color)> {
    // (位置, r, g, b)
    let rows: [(f32, f32, f32, f32); 8] = match kind {
        Metal::Chrome => [
            (0.00, 1.00, 1.00, 1.00),
            (0.14, 0.55, 0.58, 0.64),
            (0.30, 0.95, 0.97, 1.00),
            (0.46, 0.38, 0.41, 0.48),
            (0.62, 0.88, 0.91, 0.96),
            (0.78, 0.28, 0.31, 0.36),
            (0.92, 0.78, 0.82, 0.88),
            (1.00, 0.52, 0.55, 0.61),
        ],
        Metal::Gold => [
            (0.00, 1.00, 0.90, 0.55),
            (0.14, 0.62, 0.47, 0.16),
            (0.30, 0.99, 0.94, 0.70),
            (0.46, 0.45, 0.33, 0.10),
            (0.62, 0.96, 0.86, 0.52),
            (0.78, 0.40, 0.29, 0.08),
            (0.92, 1.00, 0.95, 0.78),
            (1.00, 0.58, 0.44, 0.15),
        ],
        Metal::Rose => [
            (0.00, 1.00, 0.84, 0.78),
            (0.14, 0.66, 0.46, 0.42),
            (0.30, 1.00, 0.90, 0.85),
            (0.46, 0.48, 0.32, 0.29),
            (0.62, 0.98, 0.80, 0.74),
            (0.78, 0.44, 0.29, 0.26),
            (0.92, 1.00, 0.92, 0.88),
            (1.00, 0.60, 0.42, 0.38),
        ],
        Metal::Gunmetal => [
            (0.00, 0.72, 0.77, 0.86),
            (0.14, 0.24, 0.27, 0.33),
            (0.30, 0.78, 0.83, 0.92),
            (0.46, 0.18, 0.20, 0.25),
            (0.62, 0.66, 0.71, 0.80),
            (0.78, 0.15, 0.17, 0.21),
            (0.92, 0.70, 0.75, 0.84),
            (1.00, 0.26, 0.29, 0.35),
        ],
    };
    rows.iter()
        .map(|(at, r, g, b)| (*at, c((r * 255.0) as u8, (g * 255.0) as u8, (b * 255.0) as u8, k)))
        .collect()
}

/// 刻度栏的图标：全部用基本图形拼（不带图标字体，省一个依赖）。
/// `k` 是悬停放大倍数，图标自身跟着放大，不是整块缩放。
fn rail_icon(index: usize, ink: Color, hot: Option<Color>, k: f32) -> El {
    let base = 16.0 * k;
    let u = base / 16.0;
    let hl = hot.unwrap_or(ink);
    let mut b = el().size(base, base);
    match index {
        0 => {
            // 控制台：三行日志
            for i in 0..3u8 {
                let w = if i == 2 { 6.0 } else { 10.0 } * u;
                b = b.child(
                    el().absolute(3.0 * u, (3.5 + i as f32 * 4.0) * u).size(w, 1.6 * u)
                        .radius(0.8 * u).fill(ink),
                );
            }
        }
        1 => {
            // 整合包：方框 + 中心点
            b = b
                .child(el().absolute(2.0 * u, 2.0 * u).size(12.0 * u, 12.0 * u)
                    .radius(3.2 * u).border(1.4 * u, ink))
                .child(el().absolute(6.6 * u, 6.6 * u).size(2.8 * u, 2.8 * u)
                    .radius(1.2 * u).fill(hl));
        }
        2 => {
            // 玩家：头 + 肩
            b = b
                .child(el().absolute(5.6 * u, 2.4 * u).size(4.8 * u, 4.8 * u)
                    .radius(2.4 * u).fill(ink))
                .child(el().absolute(2.8 * u, 9.2 * u).size(10.4 * u, 4.4 * u)
                    .radius(2.2 * u).fill(ink));
        }
        3 => {
            // 插件：2×2 方块
            for (dx, dy) in [(2.4f32, 2.4f32), (8.6, 2.4), (2.4, 8.6), (8.6, 8.6)] {
                b = b.child(el().absolute(dx * u, dy * u).size(5.0 * u, 5.0 * u)
                    .radius(1.6 * u).fill(ink));
            }
        }
        4 => {
            // 工具：横竖交叉（扳手/改锥的抽象）
            b = b
                .child(el().absolute(2.6 * u, 7.0 * u).size(10.8 * u, 2.2 * u)
                    .radius(1.1 * u).fill(ink))
                .child(el().absolute(6.9 * u, 2.6 * u).size(2.2 * u, 10.8 * u)
                    .radius(1.1 * u).fill(hl));
        }
        5 => {
            // 托管：靶心
            b = b
                .child(el().absolute(2.4 * u, 2.4 * u).size(11.2 * u, 11.2 * u)
                    .radius(5.6 * u).border(1.4 * u, ink))
                .child(el().absolute(6.4 * u, 6.4 * u).size(3.2 * u, 3.2 * u)
                    .radius(1.6 * u).fill(hl));
        }
        6 => {
            // 设置：两条滑杆 + 两个旋钮
            b = b
                .child(el().absolute(2.6 * u, 5.0 * u).size(10.8 * u, 1.6 * u)
                    .radius(0.8 * u).fill(ink))
                .child(el().absolute(4.4 * u, 3.6 * u).size(3.2 * u, 3.2 * u)
                    .radius(1.6 * u).fill(hl))
                .child(el().absolute(2.6 * u, 9.6 * u).size(10.8 * u, 1.6 * u)
                    .radius(0.8 * u).fill(ink))
                .child(el().absolute(8.6 * u, 8.2 * u).size(3.2 * u, 3.2 * u)
                    .radius(1.6 * u).fill(hl));
        }
        7 => {
            // 发现：放大镜（环 + 柄）
            b = b
                .child(el().absolute(2.2 * u, 2.2 * u).size(9.6 * u, 9.6 * u)
                    .radius(4.8 * u).border(1.5 * u, ink))
                .child(el().absolute(10.4 * u, 10.4 * u).size(3.4 * u, 2.0 * u)
                    .radius(1.0 * u).fill(hl));
        }
        8 => {
            // 任务：三条勾选项
            for i in 0..3u8 {
                let y = (3.4 + i as f32 * 3.8) * u;
                b = b
                    .child(el().absolute(2.6 * u, y).size(2.2 * u, 2.2 * u)
                        .radius(0.7 * u).fill(if i == 0 { hl } else { ink }))
                    .child(el().absolute(6.4 * u, y + 0.3 * u).size(7.0 * u, 1.6 * u)
                        .radius(0.8 * u).fill(ink));
            }
        }
        _ => {
            // 信息：i
            b = b
                .child(el().absolute(6.9 * u, 2.6 * u).size(2.2 * u, 2.2 * u)
                    .radius(1.1 * u).fill(hl))
                .child(el().absolute(6.9 * u, 6.4 * u).size(2.2 * u, 7.0 * u)
                    .radius(1.1 * u).fill(ink));
        }
    }
    b
}

fn rail(s: &State, t: &tok::Theme, pal: &Pal) -> El {
    // 折叠态：只留一条 14pt 的"玻璃边"，鼠标移上去才展开。
    // 这样任何页面都不会被它挤窄或挡住（之前设置页的卡片就被压到刻度栏下面）。
    if !s.rail_open {
        // 收起态同理：18pt 玻璃边 + 一个大箭头，不占排版位置。
        return col()
            .key("rail-strip")
            .w(RAIL_STRIP)
            .h_full()
            .center()
            .fill(Color::WHITE.alpha(0.012))
            .backdrop_blur(48.0)
            .on_press(|st: &mut State| st.rail_open = true)
            .on_hover_change(|st: &mut State, over, _tx| {
                if over {
                    st.rail_open = true;
                }
            })
            .child(
                el()
                    .key("rail-handle")
                    .w(18.0)
                    .h(56.0)
                    .radius(9.0)
                    .center()
                    .fill(Color::WHITE.alpha(0.10))
                    .border(1.0, Color::WHITE.alpha(0.16))
                    .child(
                        text("\u{2039}")
                            .font(TextStyle::new(22.0, 700.0))
                            .color(Color::WHITE.alpha(0.92)),
                    ),
            );
    }
    let mut items = col().w_full().gap(2.0);
    for (index, (_, label)) in TABS.iter().enumerate() {
        let on = index == s.tab;
        let hot = s.hover_rail == Some(index);
        let k = if hot { 1.34 } else { 1.0 };
        let ink = if on || hot { pal.accent } else { t.text_secondary.alpha(0.78) };
        items = items.child(
            row()
                .key(format!("rail-{index}"))
                .role("tab")
                .label(*label)
                .focusable(true)
                .w_full()
                .h(34.0)
                .padding(7.0)
                .gap(9.0)
                .center_y()
                .radius(11.0)
                .continuous_corners()
                // 选中项是"炮铜"合金的窄带反光，悬停是极淡的铬带
                .linear_gradient(
                    1.35,
                    if on {
                        metal_stops(Metal::Gunmetal, 0.34)
                    } else if hot {
                        metal_stops(Metal::Chrome, 0.12)
                    } else {
                        metal_stops(Metal::Chrome, 0.0)
                    },
                )
                .border(
                    1.0,
                    if on {
                        pal.accent.alpha(0.38)
                    } else if hot {
                        Color::WHITE.alpha(0.16)
                    } else {
                        Color::TRANSPARENT
                    },
                )
                .shadow(if on { 0.0 } else { 0.0 }, if on { 8.0 } else { 0.0 }, Color::BLACK.alpha(0.35))
                // 刻度：选中最长最亮，悬停次之，平时只是一条淡的
                .child(
                    el()
                        .w(2.0)
                        .h(if on {
                            15.0
                        } else if hot {
                            11.0
                        } else {
                            8.0
                        })
                        .radius(1.0)
                        .linear_gradient(
                            1.5708,
                            metal_stops(
                                if on { Metal::Chrome } else { Metal::Gunmetal },
                                if on { 0.95 } else if hot { 0.55 } else { 0.30 },
                            ),
                        ),
                )
                .child(rail_icon(index, ink, Some(pal.accent), k))
                .child(
                    text(*label)
                        .font(TextStyle::new(
                            11.5 * if hot { 1.05 } else { 1.0 },
                            if on { 620.0 } else if hot { 560.0 } else { 450.0 },
                        ))
                        .color(if on {
                            pal.accent
                        } else if hot {
                            t.text
                        } else {
                            t.text_secondary.alpha(0.86)
                        })
                        .truncate(),
                )
                .on_hover_change(move |st: &mut State, over, _tx| {
                    if over {
                        st.hover_rail = Some(index);
                    } else if st.hover_rail == Some(index) {
                        st.hover_rail = None;
                    }
                })
                .on_press(move |st: &mut State| st.tab = index),
        );
    }

    col()
        .key("rail")
        .w(RAIL_W)
        .h_full()
        .padding(tok::space::S3)
        .gap(tok::space::S3)
        // 展开态也要"能看见后面的东西"：几乎不着色，只靠更强的磨砂把文字衬出来。
        .fill(Color::WHITE.alpha(0.010))
        .backdrop_blur(46.0)
        .on_hover_change(|st: &mut State, over, _tx| {
            if !over {
                st.rail_open = false;
            }
        })
        // 选项组垂直居中：底部有版本号+金属条（约 38 高），上面垫同样高的一块，
        // 这样"居中"是整个窗口意义上的居中，而不是"去掉页脚后剩下那块"的居中。
        .child(
            row()
                .w_full()
                .child(el().grow(1.0))
                .child(
                    el()
                        .key("rail-collapse")
                        .role("button")
                        .label("收起右侧栏")
                        .size(26.0, 26.0)
                        .radius(9.0)
                        .center()
                        .fill(Color::WHITE.alpha(0.06))
                        .border(1.0, Color::WHITE.alpha(0.10))
                        .on_press(|st: &mut State| st.rail_open = false)
                        .child(
                            text("\u{203a}")
                                .font(TextStyle::new(17.0, 700.0))
                                .color(t.text_secondary),
                        ),
                ),
        )
        .child(col().w_full().grow(1.0).justify_center().child(items))
        .child(el().h(1.0).w_full().fill(Color::WHITE.alpha(0.07)))
        .child(
            text(format!("v{VERSION}"))
                .font(TextStyle::new(10.0, 500.0))
                .color(t.text_secondary.alpha(0.5)),
        )
        // 底部那条"液体金属"：炮铜 + 铬的窄带
        .child(
            el()
                .w_full()
                .h(3.0)
                .radius(1.5)
                .linear_gradient(1.5708, metal_stops(Metal::Chrome, 0.9)),
        )
}

/// 入口视图：平时是主界面；开服覆盖层要显示时，压在它上面。
fn view(s: &State, cx: &mut Cx<State>) -> El {
    RENDERED.store(true, std::sync::atomic::Ordering::Relaxed);
    let base = main_view(s, cx);
    let snap = s.shared.lock().unwrap_or_else(|e| e.into_inner()).clone();
    if !snap.launch.open {
        return base;
    }
    let t = tok::theme(true);
    let pal = pal();
    el()
        .w_full()
        .h_full()
        .child(base)
        .child(launch_overlay(s, &snap, &t, &pal))
}

/// 一键开服的覆盖层：半透明磨砂遮罩 + 一张液体金属卡片。
fn launch_overlay(s: &State, snap: &Shared, t: &tok::Theme, pal: &Pal) -> El {
    let l = &snap.launch;
    let accent = pal.accent;

    let stage_icon = |state: &str| -> (&'static str, Color) {
        match state {
            "ok" => ("\u{2713}", c(0x34, 0xd3, 0x99, 1.0)),
            "skip" => ("\u{2013}", t.text_secondary.alpha(0.5)),
            "busy" | "running" => ("\u{25c6}", accent),
            "fail" | "error" => ("\u{2715}", c(0xf8, 0x71, 0x71, 1.0)),
            _ => ("\u{00b7}", t.text_secondary.alpha(0.35)),
        }
    };

    // 三种打开方式：窗口（本程序）/ 网页（H5）/ 终端（TUI）。
    // 有没有 GPU 渲染能力由面板的 /api/gpu 告知（Rune 走的是 D3D12 / Vulkan）。
    // 没有就**不摆出"窗口"这张卡**——摆出来只会让人点了等一屏黑。
    let gpu_ok = snap
        .pages
        .get("gpu")
        .and_then(|v| v.get("ok"))
        .and_then(|v| v.as_bool())
        .unwrap_or(true);
    let gpu_why = snap
        .pages
        .get("gpu")
        .and_then(|v| v.get("reason"))
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    let modes: Vec<(u8, &str, &str)> = if gpu_ok {
        vec![
            (0u8, "窗口", "原生渲染（Rune）"),
            (1u8, "网页", "浏览器里开 H5 面板"),
            (2u8, "终端", "纯文字，没有显卡也能用"),
        ]
    } else {
        vec![
            (1u8, "网页", "浏览器里开 H5 面板"),
            (2u8, "终端", "纯文字，没有显卡也能用"),
        ]
    };
    let mut mode_row = row().w_full().gap(8.0);
    for (value, title, desc) in modes {
        let on = snap.launch.mode == value;
        mode_row = mode_row.child(
            col()
                .key(format!("mode-{value}"))
                .role("button")
                .label(title)
                .grow(1.0)
                .padding(10.0)
                .gap(2.0)
                .radius(10.0)
                .continuous_corners()
                .fill(if on {
                    pal.accent.alpha(0.18)
                } else {
                    Color::WHITE.alpha(0.04)
                })
                .border(1.0, if on { pal.accent.alpha(0.55) } else { Color::WHITE.alpha(0.09) })
                .on_press(move |st: &mut State| {
                    if let Ok(mut g) = st.shared.lock() {
                        g.launch.mode = value;
                        g.stamp += 1;
                    }
                })
                .child(
                    text(title)
                        .font(TextStyle::new(12.5, if on { 650.0 } else { 550.0 }))
                        .color(if on { pal.accent } else { t.text }),
                )
                .child(
                    text(desc)
                        .font(TextStyle::new(11.0, 500.0))
                        .color(t.text_secondary.alpha(0.75)),
                ),
        );
    }

    let mut rows = col().w_full().gap(1.0);
    for (id, label) in LAUNCH_STAGES {
        let (state, detail) = l
            .stages
            .iter()
            .find(|(sid, _, _)| sid == id)
            .map(|(_, st, d)| (st.clone(), d.clone()))
            .unwrap_or(("waiting".to_string(), String::new()));
        let (glyph, colour) = stage_icon(&state);
        rows = rows.child(
            row()
                .key(format!("ln-{id}"))
                .w_full()
                .h(30.0)
                .gap(10.0)
                .center_y()
                .child(text(glyph).font(TextStyle::new(12.5, 700.0)).color(colour).w(14.0))
                .child(text(label).font(TextStyle::new(13.0, 520.0)).color(t.text.alpha(0.92)).w(112.0))
                .child(
                    text(detail)
                        .font(TextStyle::new(12.0, 450.0))
                        .color(if state == "fail" || state == "error" {
                            c(0xf8, 0x71, 0x71, 1.0)
                        } else {
                            t.text_secondary.alpha(0.8)
                        })
                        .truncate(),
                ),
        );
    }

    let done = l.stages.iter().filter(|(_, st, _)| st == "ok").count();
    let frac = done as f32 / LAUNCH_STAGES.len() as f32;

    // 两个来源按钮：选中态是"炮铜"液体金属，未选中是极淡的铬带
    let mut modes = row().gap(10.0);
    for (online, name, sub) in [
        (false, "离线", "只用包里的东西 · 不联网"),
        (true, "在线", "走 CERNET / 清华镜像拿最新"),
    ] {
        let on = s.launch_online == online;
        let mode_key: &'static str = if online { "online" } else { "offline" };
        modes = modes.child(
            col()
                .key(format!("ln-mode-{mode_key}"))
                .role("button")
                .label(name)
                .focusable(true)
                .w(232.0)
                .padding(12.0)
                .gap(3.0)
                .radius(14.0)
                .continuous_corners()
                .linear_gradient(
                    1.4,
                    if on {
                        metal_stops(Metal::Gunmetal, 0.36)
                    } else {
                        metal_stops(Metal::Chrome, 0.08)
                    },
                )
                .border(1.0, if on { accent.alpha(0.5) } else { Color::WHITE.alpha(0.09) })
                .child(
                    text(name)
                        .font(TextStyle::new(14.0, 620.0))
                        .color(if on { accent } else { t.text.alpha(0.9) }),
                )
                .child(
                    text(sub)
                        .font(TextStyle::new(11.5, 450.0))
                        .color(t.text_secondary.alpha(0.75)),
                )
                .on_press(move |s: &mut State| {
                    s.launch_online = online;
                    if !s.shared.lock().unwrap_or_else(|e| e.into_inner()).launch.busy {
                        let mut g = s.shared.lock().unwrap_or_else(|e| e.into_inner());
                        g.launch.requested = Some(mode_key.to_string());
                        g.launch.open = true;
                        g.launch.failed = false;
                        g.launch.status = "开始…".into();
                        g.stamp += 1;
                    }
                }),
        );
    }

    let card = col()
        .key("launch-card")
        .w(620.0)
        .padding(26.0)
        .gap(14.0)
        .radius(22.0)
        .continuous_corners()
        .linear_gradient(1.5, metal_stops(Metal::Chrome, 0.10))
        .border(1.0, if l.failed { c(0xf8, 0x71, 0x71, 0.55) } else { Color::WHITE.alpha(0.14) })
        .shadow(0.0, 40.0, Color::BLACK.alpha(0.55))
        .child(
            row()
                .w_full()
                .gap(10.0)
                .center_y()
                .child(text("一键开服").font(TextStyle::new(19.0, 700.0)).color(t.text))
                .child(
                    text(format!("v{VERSION}"))
                        .font(TextStyle::new(11.5, 500.0))
                        .color(t.text_secondary.alpha(0.6)),
                )
                .child(spacer())
                .child(
                    text(if l.busy { "进行中" } else if l.failed { "失败" } else { "就绪" })
                        .font(TextStyle::new(11.5, 600.0))
                        .color(if l.busy {
                            accent
                        } else if l.failed {
                            c(0xf8, 0x71, 0x71, 1.0)
                        } else {
                            c(0x34, 0xd3, 0x99, 1.0)
                        }),
                ),
        )
        .child(
            text("检测离线包 → 准备运行时 → 安装依赖 → 部署服务 → 准备 Java → 启动面板")
                .font(TextStyle::new(12.0, 450.0))
                .color(t.text_secondary.alpha(0.8))
                .truncate(),
        )
        .child(modes)
        .child(mode_row)
        .child(if gpu_ok {
            col().w_full().h(0.0)
        } else {
            col()
                .w_full()
                .padding(9.0)
                .gap(2.0)
                .radius(8.0)
                .continuous_corners()
                .fill(Color::WHITE.alpha(0.03))
                .border(1.0, Color::WHITE.alpha(0.08))
                .child(
                    text("这台机器没有 GPU 渲染能力，窗口模式已隐藏")
                        .font(TextStyle::new(11.5, 600.0))
                        .color(Color::WHITE.alpha(0.72)),
                )
                .child(
                    text(if gpu_why.is_empty() {
                        "用「网页」或「终端」都能把服务开起来。".to_string()
                    } else {
                        format!("用「网页」或「终端」都能把服务开起来。原因：{gpu_why}")
                    })
                    .font(TextStyle::new(11.0, 500.0))
                    .color(Color::WHITE.alpha(0.5)),
                )
        })        .child(rows)
        .child(
            el()
                .w_full()
                .h(4.0)
                .radius(2.0)
                .linear_gradient(1.5708, metal_stops(Metal::Chrome, 0.85))
                .w_frac(frac.max(0.02)),
        )
        .child(
            row()
                .w_full()
                .gap(10.0)
                .center_y()
                .child(
                    text(if l.status.is_empty() {
                        "选择来源后自动开始".to_string()
                    } else {
                        l.status.clone()
                    })
                    .font(TextStyle::new(12.0, 500.0))
                    .color(if l.failed {
                        c(0xf8, 0x71, 0x71, 1.0)
                    } else {
                        t.text_secondary.alpha(0.85)
                    })
                    .truncate(),
                )
                .child(spacer())
                .child(
                    text(if l.url.is_empty() { String::new() } else { l.url.clone() })
                        .font(TextStyle::new(11.5, 500.0).mono())
                        .color(accent.alpha(0.9)),
                ),
        )
        // 面板起来之后主动问一句"要不要远程连接"——现在只有 127.0.0.1 能开。
        .child(if !l.failed {
            col()
                .w_full()
                .gap(6.0)
                .padding(tok::space::S3)
                .radius(tok::radius::MD)
                .continuous_corners()
                .fill(Color::WHITE.alpha(0.04))
                .border(1.0, accent.alpha(0.25))
                .child(
                    text("面板已经就绪，但现在只有本机能打开。想让手机或朋友连，二选一：")
                        .font(TextStyle::new(12.0, 500.0))
                        .color(t.text_secondary.alpha(0.92)),
                )
                .child(
                    text("A · SSH 隧道（不动路由器）：ssh -N -L 8413:127.0.0.1:8413 用户@服务器 -p 端口")
                        .font(TextStyle::new(11.5, 500.0).mono())
                        .color(accent.alpha(0.95))
                        .truncate(),
                )
                .child(
                    text("B · 公网映射：路由器把 8413/TCP 映射到本机，面板用 --host 0.0.0.0 启动")
                        .font(TextStyle::new(11.5, 500.0).mono())
                        .color(t.text_secondary.alpha(0.88))
                        .truncate(),
                )
        } else {
            el().h(0.0)
        })
        .child(
            row()
                .w_full()
                .gap(8.0)
                .center_y()
                .child(spacer())
                .child(
                    chip(
                        if snap.launch.failed {
                            "重新开一次"
                        } else if snap.launch.stages.is_empty() {
                            "开始部署"
                        } else {
                            "重开一次"
                        },
                        true,
                        t,
                        accent,
                    )
                    .on_press(|s: &mut State| {
                        let mode = if s.launch_online { "online" } else { "offline" };
                        let mut g = s.shared.lock().unwrap_or_else(|e| e.into_inner());
                        if !g.launch.busy {
                            g.launch.requested = Some(mode.to_string());
                            g.launch.failed = false;
                            g.launch.status = "开始…".into();
                            g.launch.open = true;
                            g.stamp += 1;
                        }
                    }),
                )
                .child(
                    chip("稍后", false, t, accent).on_press(|s: &mut State| {
                        let mut g = s.shared.lock().unwrap_or_else(|e| e.into_inner());
                        g.launch.open = false;
                        g.stamp += 1;
                    }),
                ),
        );

    // 必须 absolute：根节点是纵向排列，不定位的话覆盖层会被挤到窗口下面去
    el()
        .key("launch-scrim")
        .absolute(0.0, 0.0)
        .w_full()
        .h_full()
        .center()
        .fill(Color::BLACK.alpha(0.62))
        .backdrop_blur(16.0)
        .child(card)
}

fn page_monitor(snap: &Shared, t: &tok::Theme, accent: Color) -> El {
    let mut rows = Vec::new();
    let status = match page_of(snap, "monitor") {
        Some(v) if walk(v, "running").and_then(Value::as_bool) == Some(true) => "运行中",
        Some(v) if walk(v, "installed").and_then(Value::as_bool) == Some(true) => "已停止",
        Some(_) => "未安装",
        None => "无法读取，请打开配置向导查看",
    };
    rows.push(kv(t, "监控状态", status.to_string()));
    rows.push(note(t, "监控独立运行。配置和测试通知在浏览器向导中完成。"));
    rows.push(chip("配置与发送测试", true, t, accent).on_press(|_: &mut State| {
        open_browser(concat!("http://127.0.0.1:8413", "/monitor"));
    }));
    page_root(vec![card("monitor", t, "实例监控", "选装", accent, 560.0, rows)])
}

fn main_view(s: &State, _: &mut Cx<State>) -> El {
    let snap = s.snapshot();
    let t = tok::theme(true);
    let pal = pal();
    let accent = pal.accent;
    let server = snap.servers.get(s.selected).cloned();
    let page = match s.tab {
        0 => page_home(&snap, &t, accent),
        2 => page_pack(&snap, &t, accent),
        3 => page_worlds(&snap, &t, accent),
        4 => page_players(&snap, &t, accent),
        5 => page_plugins(&snap, &t, accent),
        6 => page_tunnel(&snap, &t, accent),
        7 => page_doctor(&snap, &t, accent, server.as_ref()),
        8 => page_tools(&snap, &t, accent, server.as_ref()),
        9 => page_host(&snap, &t, accent),
        10 => page_settings(&snap, s, &t, accent, server.as_ref()),
        11 => page_discover(&snap, &t, accent),
        12 => page_tasks(&snap, &t, accent),
        13 => page_info(&snap, &t, accent, server.as_ref()),
        14 => page_monitor(&snap, &t, accent),
        15 => page_palette(&snap, &t, accent),
        _ => console(&snap, &t),
    };
    // 三层叠出来的"底色"：底色 → 自上而下的渐变 → 顶部一条金属细线。
    // 有这层渐变，上面那些半透明玻璃才有东西可以"糊"，否则 blur 出来是一片纯黑。
    el()
        .key("root")
        .w_full()
        .h_full()
        .fill(pal.bg_bottom)
        .child(
            el()
                .key("wash")
                .absolute(0.0, 0.0)
                .w_full()
                .h_full()
                .linear_gradient(1.5708, [(0.0, pal.bg_top), (1.0, pal.bg_bottom)]),
        )
        .child(
            el()
                .key("sheen")
                .absolute(0.0, 0.0)
                .w_full()
                .h(2.0)
                .linear_gradient(0.0, metal_h(&pal)),
        )
        .child(
            el()
                .key("stage")
                .w_full()
                .h_full()
                // 主内容铺满整个窗口。左/右两条侧边是 absolute 抽屉，"盖"在内容上，
                // 收起或展开都不会让主页面重新排版（用户明确要的是覆盖，不是挤压）。
                .child(
                    col()
                        .key("content")
                        .grow(1.0)
                        .h_full()
                        .min_w(0.0)
                        // 留出两条收起条的宽度（18），这样收起态文字不会被压在边上；
                        // 这个内边距是常量，抽屉展开时只会"盖"上来，不会让内容重新排版。
                        .px(18.0)
                        .child(topbar(server.as_ref(), &snap, &t, accent))
                        .child(el().h(1.0).w_full().fill(Color::WHITE.alpha(0.06)))
                        .child(el().grow(1.0).w_full().child(page))
                        .child(statusbar(server.as_ref(), &snap, &t)),
                )
                .child(
                    el()
                        .key("drawer-left")
                        .absolute(0.0, 0.0)
                        .h_full()
                        .child(sidebar(s, &snap, &t, accent, &pal)),
                )
                .child(
                    el()
                        .key("drawer-right")
                        .absolute(0.0, 0.0)
                        .w_full()
                        .h_full()
                        .child(
                            row()
                                .w_full()
                                .h_full()
                                .child(el().grow(1.0))
                                .child(rail(s, &t, &pal)),
                        ),
                ),
        )
}

impl State {
    fn queue_action(&mut self, action: Action) {
        let Some(server) = self.current() else { return };
        let mut guard = self.shared.lock().unwrap_or_else(|e| e.into_inner());
        guard.pending = Some((server.name, action));
        guard.notice = Some(format!("正在{}…", action.verb()));
        guard.stamp += 1;
    }

    /// 往命令队列里塞一条：路径 + JSON 体 + 给人看的说明。
    /// 顺手把 `stopped_all` 乐观地改掉——按钮点下去就该立刻变样，别等 HTTP 回来。
    fn queue_cmd(&mut self, path: &str, body: &str, label: &str) {
        let mut guard = self.shared.lock().unwrap_or_else(|e| e.into_inner());
        guard.command = Some((path.to_string(), body.to_string(), label.to_string()));
        if path.contains("stop-all") {
            guard.stopped_all = true;
        } else if path.contains("resume") {
            guard.stopped_all = false;
        }
        guard.notice = Some(format!("{label}…"));
        guard.stamp += 1;
    }

    fn selected_shared(&self) -> Arc<Mutex<usize>> {
        Arc::clone(&self.cursor)
    }
}

// ---------------------------------------------------------------- 入口

/// 找到包里的 Python：优先 vendor 自带的，其次 PATH 上的。
// ---------------------------------------------------------------- 进程级：先说人话再开界面

#[cfg(windows)]
#[allow(unsafe_code)]
#[link(name = "user32")]
unsafe extern "system" {
    fn MessageBoxW(hwnd: isize, text: *const u16, caption: *const u16, kind: u32) -> i32;
}

#[cfg(windows)]
#[allow(unsafe_code)]
#[link(name = "kernel32")]
unsafe extern "system" {
    fn CreateMutexW(attr: usize, owner: i32, name: *const u16) -> isize;
    fn GetLastError() -> u32;
    fn LoadLibraryW(path: *const u16) -> isize;
}

fn wide(text: &str) -> Vec<u16> {
    text.encode_utf16().chain(std::iter::once(0)).collect()
}

/// 弹一个系统对话框。图形界面自己起不来的时候，这是唯一还能跟人说话的东西。
#[allow(unsafe_code)]
fn alert(title: &str, body: &str) {
    #[cfg(windows)]
    unsafe {
        MessageBoxW(0, wide(body).as_ptr(), wide(title).as_ptr(), 0x0000_0010);
    }
    #[cfg(not(windows))]
    {
        eprintln!("{title}: {body}");
    }
}

/// 单实例：双击第二次不要再开一个窗口，直接退出。
/// 用命名互斥量而不是锁文件——进程被杀掉时内核会自动释放，不会留下"删不掉的锁"。
#[cfg(windows)]
#[allow(unsafe_code)]
fn claim_single_instance(name: &str) -> bool {
    const ERROR_ALREADY_EXISTS: u32 = 183;
    unsafe {
        let handle = CreateMutexW(0, 0, wide(name).as_ptr());
        if handle == 0 {
            return true; // 拿不到互斥量就别拦着用户
        }
        GetLastError() != ERROR_ALREADY_EXISTS
    }
}

/// 开界面之前先确认"这台机器能不能跑"，不能跑就直接给一句人话。
#[allow(unsafe_code)]
fn preflight() -> Result<(), String> {
    // QA / 只想看界面：MCAUTO_CLIENT_SKIP_PREFLIGHT=1 直接放行。
    if std::env::var("MCAUTO_CLIENT_SKIP_PREFLIGHT").map(|v| v == "1").unwrap_or(false) {
        return Ok(());
    }
    let dir = std::env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(|p| p.to_path_buf()))
        .ok_or_else(|| "找不到自己所在的目录（exe 是被直接执行的吗？）".to_string())?;

    // 1) 目录得能写：后面要建 .mc-tmp、vendor、日志都在这儿
    let probe = dir.join(".mc-write-test");
    match std::fs::write(&probe, b"ok") {
        Ok(_) => {
            let _ = std::fs::remove_file(&probe);
        }
        Err(_) => {
            return Err(format!(
                "程序目录不能写：{}\n\n\
                 常见原因：\n\
                 · 解压到了 C:\\Program Files 这种要管理员权限的地方 → 换到 D:\\ 或用户目录；\n\
                 · 目录设了只读 / 被安全软件锁住；\n\
                 · 直接在压缩包内运行（未解压）。",
                dir.display()
            ));
        }
    }

    // 2) 得有一个能用的 Python：包内 vendor\py 优先（Linux 上没有 vendor/py，用系统的 python3）
    #[cfg(windows)]
    let bundled = dir.join("vendor").join("py").join("python.exe");
    #[cfg(not(windows))]
    let bundled = dir.join("vendor").join("py").join("bin").join("python3");
    // Linux 上离线包不自带解释器（发行版自带），除了包内路径还要认系统的。
    let system_py = std::path::Path::new("/usr/bin/python3").is_file()
        || std::path::Path::new("/usr/local/bin/python3").is_file()
        || std::path::Path::new("/usr/bin/python").is_file();
    let have_py = bundled.is_file() || system_py || std::env::var("MCAUTO_LAUNCH_PY").is_ok();
    if !have_py {
        return Err(format!(
            "{} 上没找到可用的 Python：包内 {} 不在，系统 python3 也没有。\n\n\
            说明这个目录不是完整的离线包。请重新解压对应平台的包\n\
            （Windows 是 mcauto-offline-*-windows-x64.zip，Linux 是 mcauto-offline-*-linux-x64.tar.gz），\n\
            或者先双击目录里的 Setup-Offline.cmd 把依赖补齐。",
            std::env::consts::OS,
            bundled.display(),
        ));
    }

    // 3) 图形栈：远程桌面 / 精简系统上 d3d12 可能根本没有
    #[cfg(windows)]
    unsafe {
        if LoadLibraryW(wide("d3d12.dll").as_ptr()) == 0 {
            return Err(
                "这台机器上找不到 d3d12.dll，开不了图形界面。\n\n\
                 典型场景：Windows Server 没装「桌面体验」、或者远程桌面会话没有显卡加速。\n\
                 先用命令行版本：双击目录里的 mcauto.cmd，或执行 mcauto web --port 8413。"
                    .to_string(),
            );
        }
    }

    Ok(())
}

/// 界面 25 秒还没画出第一帧，就认定图形栈卡住了：给一句人话然后退出，
/// 而不是让用户对着一个"无响应"的黑窗口。
fn spawn_frame_watchdog() {
    std::thread::spawn(|| {
        for _ in 0..50 {
            std::thread::sleep(std::time::Duration::from_millis(500));
            if RENDERED.load(std::sync::atomic::Ordering::Relaxed) {
                return;
            }
        }
        alert(
            "mcauto 界面起不来",
            "窗口创建了，但 25 秒内一帧都没画出来。\n\n\
             常见原因：\n\
             · 远程桌面会话里没有显卡加速（换成本机登录再试，或改用命令行）；\n\
             · Windows Server 缺「桌面体验」/ 没有装显卡驱动；\n\
             · 安全软件拦了图形初始化。\n\n\
             命令行照样能用：双击 mcauto.cmd，或执行 mcauto web --port 8413。",
        );
        std::process::exit(3);
    });
}

fn launch_python() -> std::path::PathBuf {
    if let Ok(p) = std::env::var("MCAUTO_LAUNCH_PY") {
        return std::path::PathBuf::from(p);
    }
    if let Ok(exe) = std::env::current_exe()
        && let Some(dir) = exe.parent()
    {
        let bundled = dir.join("vendor").join("py").join("python.exe");
        if bundled.is_file() {
            return bundled;
        }
    }
    std::path::PathBuf::from("python")
}

/// 真正跑一次开服流程。阻塞，所以只在后台线程里调。
/// 把面板地址交给系统浏览器。失败就算了——地址已经显示在状态行里，手点也能开。
fn open_browser(url: &str) {
    if url.is_empty() {
        return;
    }
    #[cfg(windows)]
    {
        let _ = std::process::Command::new("cmd")
            .args(["/c", "start", "", url])
            .spawn();
    }
    #[cfg(not(windows))]
    {
        let _ = std::process::Command::new("xdg-open").arg(url).spawn();
    }
}

/// 终端模式：单独开一个控制台窗口跑 `mcauto.launcher --tui`。
/// 60% 键盘没有方向键，TUI 里用 1/2 直接选，不依赖上下键。
fn spawn_tui(dir: Option<&std::path::Path>) {
    let py = launch_python();
    let mut cmd = std::process::Command::new(py);
    if let Some(dir) = dir {
        cmd.current_dir(dir);
        cmd.env("MCAUTO_VENDOR", dir.join("vendor"));
    }
    cmd.args([
        "-m",
        "mcauto.launcher",
        "--tui",
        "--port",
        "8413",
        "--no-browser",
    ]);
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NEW_CONSOLE: u32 = 0x0000_0010;
        cmd.creation_flags(CREATE_NEW_CONSOLE);
    }
    let _ = cmd.spawn();
}

fn run_launch(shared: Arc<Mutex<Shared>>, waker: Waker, mode: String) {
    use std::process::{Command, Stdio};

    let set = |stage: &str, state: &str, detail: &str| {
        let mut g = shared.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(slot) = g.launch.stages.iter_mut().find(|(id, _, _)| id == stage) {
            slot.1 = state.to_string();
            slot.2 = detail.to_string();
        } else {
            g.launch.stages.push((stage.to_string(), state.to_string(), detail.to_string()));
        }
        g.launch.status = format!("{detail}");
        g.stamp += 1;
        waker();
    };

    {
        let mut g = shared.lock().unwrap_or_else(|e| e.into_inner());
        g.launch.stages.clear();
        g.launch.busy = true;
        g.launch.failed = false;
        g.launch.open = true;
        g.launch.url.clear();
        for (id, _) in LAUNCH_STAGES {
            g.launch.stages.push((id.to_string(), "waiting".to_string(), String::new()));
        }
        g.launch.status = if mode == "online" { "在线：走镜像拿最新版…".into() } else { "离线：只用包里的东西…".into() };
        g.stamp += 1;
    }
    waker();

    let dir = std::env::current_exe().ok().and_then(|e| e.parent().map(|p| p.to_path_buf()));
    let py = launch_python();
    // 包里的 CPython 是 embeddable 版，带 python312._pth（等于 -I 隔离模式）：
    // PYTHONPATH 会被忽略、cwd 也不在 sys.path 里，所以不能直接 -m，
    // 必须自己把包目录塞进 sys.path 再 runpy 跑起来。
    const BOOTSTRAP: &str =
        "import sys; sys.path.insert(0, sys.argv.pop(1)); import runpy; runpy.run_module('mcauto.launcher', run_name='__main__')";
    let mut cmd = Command::new(&py);
    cmd.arg("-u").arg("-c").arg(BOOTSTRAP);
    if let Some(dir) = &dir {
        cmd.arg(dir.to_string_lossy().to_string());
    } else {
        cmd.arg(".");
    }
    cmd.args(["--mode", &mode, "--port", "8413", "--format", "tsv", "--no-browser"])
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    if let Some(dir) = &dir {
        cmd.current_dir(dir);
        let tmp = dir.join(".mc-tmp");
        let _ = std::fs::create_dir_all(&tmp);
        cmd.env("MCAUTO_VENDOR", dir.join("vendor"));
        cmd.env("TMP", &tmp).env("TEMP", &tmp).env("TMPDIR", &tmp);
    }
    cmd.env("PYTHONUTF8", "1").env("PYTHONIOENCODING", "utf-8");

    // 不加 CREATE_NO_WINDOW 的话，Windows 会为这个子进程开一个黑色控制台窗口——
    // 那正是"自动打开两个窗口"里多余的那个。
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }

    let mut child = match cmd.spawn() {
        Ok(c) => c,
        Err(e) => {
            set("preflight", "fail", &format!("拉不起 Python（{e}）：这台机器上还没装，或者 vendor\\py 不在"));
            let mut g = shared.lock().unwrap_or_else(|e2| e2.into_inner());
            g.launch.busy = false;
            g.launch.failed = true;
            g.stamp += 1;
            waker();
            return;
        }
    };

    if let Some(out) = child.stdout.take() {
        use std::io::{BufRead, BufReader};
        let mut reader = BufReader::new(out);
        let mut line = String::new();
        loop {
            line.clear();
            match reader.read_line(&mut line) {
                Ok(0) => break,
                Ok(_) => {
                    let raw = line.trim_end();
                    if raw.is_empty() {
                        continue;
                    }
                    let mut parts = raw.split('\t');
                    let id = parts.next().unwrap_or("").to_string();
                    let state = parts.next().unwrap_or("").to_string();
                    let detail = parts.collect::<Vec<_>>().join(" ");
                    if detail.starts_with("http://") {
                        let mut g = shared.lock().unwrap_or_else(|e| e.into_inner());
                        g.launch.url = detail.clone();
                        g.stamp += 1;
                        waker();
                    }
                    set(&id, &state, &detail);
                }
                Err(_) => break,
            }
        }
    }

    let code = child.wait().map(|s| s.success()).unwrap_or(false);
    {
        let mut g = shared.lock().unwrap_or_else(|e| e.into_inner());
        g.launch.busy = false;
        g.launch.failed = !code;
        // 跑成功了就把覆盖层收起来，直接看控制台
        if code {
            g.launch.open = false;
            // 选了什么模式，就在开服完成后把人送到那个界面。
            match g.launch.mode {
                1 => open_browser(&g.launch.url),
                2 => spawn_tui(None),
                _ => {}
            }
            g.launch.status = if g.launch.url.is_empty() {
                "面板就绪".into()
            } else {
                format!("面板就绪 {}", g.launch.url.clone())
            };
        } else {
            g.launch.open = true;
            if g.launch.status.is_empty() {
                g.launch.status = "开服失败，看下面哪一步红了".into();
            }
        }
        g.stamp += 1;
    }
    waker();
}


/// 关窗时把服务器停干净：先 POST /api/stop-all，再 POST /api/shutdown 让面板自己退出。
/// 都在后台线程里做，窗口该关就关，不阻塞 UI。
fn shutdown_everything() {
    // 必须同步：窗口一关进程就没了，后台线程会被一起干掉，请求根本发不出去。
    match http_post_json_timeout("/api/stop-all", "{}", 25) {
        Ok((code, _)) => eprintln!("[client] 关窗停服：stop-all HTTP {code}"),
        Err(e) => eprintln!("[client] 关窗停服失败：{e}"),
    }
    match http_post_json_timeout("/api/shutdown", "{}", 6) {
        Ok((code, _)) => eprintln!("[client] 面板退出：HTTP {code}"),
        Err(e) => eprintln!("[client] 面板退出失败：{e}"),
    }
}

/// 盯着 `launch.requested` 的小线程：按钮只写一个字符串，真正的活在它这儿干。
fn spawn_launch_watch(shared: Arc<Mutex<Shared>>, waker: Waker) {
    thread::spawn(move || loop {
        thread::sleep(Duration::from_millis(250));
        let want = {
            let mut g = shared.lock().unwrap_or_else(|e| e.into_inner());
            if g.launch.busy {
                None
            } else if let Some(mode) = g.launch.requested.take() {
                Some(mode)
            } else if !g.launch.tried && g.error.is_some() {
                // 连不上面板：**不再自动开跑**，只把选择器摆出来让人自己点。
                // （用户明确要求"每次打开都先问用哪种方式运行"，自动开跑会把这个问题跳过去。）
                g.launch.tried = true;
                g.launch.open = true;
                g.launch.status = "还没有在跑的服务，先在下面选一种方式".into();
                g.stamp += 1;
                None
            } else {
                None
            }
        };
        if let Some(mode) = want {
            run_launch(Arc::clone(&shared), waker.clone(), mode);
        }
    });
}

fn static_mode() -> bool {
    // 出图/自测：MCAUTO_CLIENT_DEMO=1 也当"静态场景"，灌演示数据、不起轮询线程。
    if std::env::var("MCAUTO_CLIENT_DEMO").map(|v| v == "1").unwrap_or(false) {
        return true;
    }
    std::env::args().any(|a| {
        matches!(
            a.as_str(),
            "--snap" | "--frames" | "--video" | "--tree" | "--script" | "--at" | "--settle"
        )
    })
}

fn demo_servers() -> Vec<Server> {
    vec![
        Server {
            name: "cobblemon-fabric".into(),
            loaders: "fabric 0.20.1".into(),
            minecraft: "1.21.1".into(),
            memory: "5G".into(),
            port: 25565,
            running: true,
            pid: Some(15648),
        },
        Server {
            name: "paper-test".into(),
            loaders: "paper 1.21.11-132".into(),
            minecraft: "1.21.11".into(),
            memory: "5G".into(),
            port: 25566,
            running: true,
            pid: Some(3860),
        },
        Server {
            name: "vanilla-smp".into(),
            loaders: "vanilla".into(),
            minecraft: "1.21.4".into(),
            memory: "4G".into(),
            port: 25567,
            running: false,
            pid: None,
        },
    ]
}

fn demo_logs() -> Vec<String> {
    [
        "[20:14:02] [Server thread/INFO]: Starting minecraft server version 1.21.1",
        "[20:14:03] [Server thread/INFO]: Loading properties",
        "[20:14:03] [Server thread/INFO]: Default game type: SURVIVAL",
        "[20:14:06] [Server thread/INFO]: Preparing level \"world\"",
        "[20:14:09] [Server thread/WARN]: Can't keep up! Is the server overloaded? Running 2140ms behind",
        "[20:14:12] [Server thread/INFO]: Done (8.412s)! For help, type \"help\"",
        "[20:14:12] [Server thread/INFO]: Starting remote control listener",
        "[20:14:12] [Thread RCON Listener #1/INFO]: RCON running on 0.0.0.0:25575",
        "[20:15:41] [Server thread/INFO]: Cobblemon: Loaded 1.8.4 (1024 species)",
        "[20:16:02] [Server thread/INFO]: Saving chunks for level 'ServerLevel[world]'/minecraft:overworld",
        "[20:16:19] [RCON Client /127.0.0.1 #4/INFO]: Thread RCON Client shutting down",
        "[20:16:22] [Server thread/ERROR]: Failed to load advancement data for player Steve",
        "[20:16:22] [Server thread/INFO]: Steve joined the game",
        "[20:17:04] [Server thread/INFO]: <Steve> 有人吗",
        "[20:17:31] [Server thread/INFO]: [Not Secure] <Alex> 来了来了",
    ]
    .iter()
    .map(|s| s.to_string())
    .collect()
}

fn demo_system() -> System {
    System {
        cpu_percent: Some(12.0),
        cpu_count: 16,
        mem_used_mb: 19_400.0,
        mem_total_mb: 23_700.0,
        disk_free_gb: 105.0,
        disk_total_gb: 476.0,
        host: "demo-server".into(),
    }
}

fn main() {
    // 顺序很重要：先确认这台机器能跑，再拦重复启动，最后才创建窗口。
    // 反过来做（先开窗口再检查）在这类机器上会留下一个"黑窗口 + 无响应"。
    // 无头出图（--snap/--tree/--script）不碰真实环境：它可能就跑在没有 vendor、
    // 没有 d3d12 的机器上，那是测试工具本身，不是产品启动路径。
    let headless = std::env::args().any(|a| a == "--snap" || a == "--tree" || a == "--script");
    if !headless {
        if let Err(why) = preflight() {
            alert("mcauto 起不来", &why);
            std::process::exit(2);
        }
        #[cfg(windows)]
        if !claim_single_instance("Local\\mcauto-client-singleton") {
            return;
        }
        spawn_frame_watchdog();
    }

    let shared = Arc::new(Mutex::new(Shared {
        system: System {
            cpu_count: std::thread::available_parallelism().map(|n| n.get() as u32).unwrap_or(0),
            ..System::default()
        },
        ..Shared::default()
    }));
    let cursor = Arc::new(Mutex::new(0usize));
    let focus = Arc::new(Mutex::new((0usize, 0usize)));
    let static_mode = static_mode();

    if static_mode {
        // 无头：不连面板，灌一份稳定的演示数据，出图才可复现。
        let mut guard = shared.lock().unwrap_or_else(|e| e.into_inner());
        guard.servers = demo_servers();
        guard.logs = demo_logs();
        guard.system = demo_system();
        // 无头出图时每个页签都要有数据可看，否则截出来全是"正在读…"
        guard.pages.extend(demo_pages());
        guard.stamp = 1;
    }

    let shared_for_state = Arc::clone(&shared);
    let cursor_for_state = Arc::clone(&cursor);
    let focus_for_state = Arc::clone(&focus);
    let spec = AppSpec::<State> {
        setup: Some(move |s: &mut State, waker: Waker| {
            // 出图/自测用：跳过"先问用哪种方式运行"的覆盖层，直接看主界面。
            if std::env::var("MCAUTO_CLIENT_NO_LAUNCH").map(|v| v == "1").unwrap_or(false) {
                let mut guard = s.shared.lock().unwrap_or_else(|e| e.into_inner());
                guard.launch.open = false;
                guard.stamp += 1;
            }
            if s.static_mode {
                return;
            }
            spawn_pollers(Arc::clone(&s.shared), waker.clone(), Arc::clone(&s.cursor));
            spawn_commands(Arc::clone(&s.shared), waker.clone());
            // 合并版的另一半：把开服流程也挂在这个进程里
            spawn_launch_watch(Arc::clone(&s.shared), waker.clone());
            spawn_page_poller(Arc::clone(&s.shared), waker, Arc::clone(&s.focus));
        }),
        scenes: &[
            ("demo", |s| {
                let mut guard = s.shared.lock().unwrap_or_else(|e| e.into_inner());
                guard.servers = demo_servers();
                guard.logs = demo_logs();
                guard.system = demo_system();
                guard.stamp += 1;
            }),
            ("empty", |s| {
                let mut guard = s.shared.lock().unwrap_or_else(|e| e.into_inner());
                guard.servers.clear();
                guard.logs.clear();
                guard.system = demo_system();
                guard.stamp += 1;
            }),
            ("stopped", |s| {
                s.selected = 2;
                let mut guard = s.shared.lock().unwrap_or_else(|e| e.into_inner());
                guard.servers = demo_servers();
                guard.logs = demo_logs();
                guard.system = demo_system();
                guard.stamp += 1;
            }),
            ("tabs", |s| {
                s.tab = 4;
                s.shared
                    .lock()
                    .unwrap_or_else(|e| e.into_inner())
                    .pages
                    .extend(demo_pages());
                let mut guard = s.shared.lock().unwrap_or_else(|e| e.into_inner());
                guard.servers = demo_servers();
                guard.logs = demo_logs();
                guard.system = demo_system();
                guard.stamp += 1;
            }),
            ("launch", |s| {
                {
                    let mut g = s.shared.lock().unwrap_or_else(|e| e.into_inner());
                    g.servers = demo_servers();
                    g.logs = demo_logs();
                    g.system = demo_system();
                    g.stamp += 1;
                }
                let mut g = s.shared.lock().unwrap_or_else(|e| e.into_inner());
                g.launch.open = true;
                g.launch.busy = true;
                g.launch.stages = vec![
                    ("preflight".into(), "ok".into(), "vendor · jar 3 · 轮子 28 · JDK 1".into()),
                    ("python".into(), "ok".into(), "3.12.10（包内自带）python.exe".into()),
                    ("deps".into(), "ok".into(), "用包里的轮子装好了，全程没联网".into()),
                    ("core".into(), "skip".into(), "已经是 1.21.0，跳过".into()),
                    ("java".into(), "busy".into(), "找 Java 21…".into()),
                    ("panel".into(), "waiting".into(), "".into()),
                    ("open".into(), "waiting".into(), "".into()),
                    ("trim".into(), "waiting".into(), "".into()),
                ];
                g.launch.status = "正在开服…".into();
                g.stamp += 1;
            }),
            ("offline", |s| {
                let mut guard = s.shared.lock().unwrap_or_else(|e| e.into_inner());
                guard.error = Some("连不上面板：请先跑一次 Setup-Offline.cmd".into());
                guard.stamp += 1;
            }),
        ],
        // AppSpec::new 的 init 是 **fn 指针**（不能捕获环境），真正带环境的初始化
        // 要在 App::init 里给——这也是官方 launcher 示例的做法。
        ..AppSpec::new("mcauto", (1180.0, 760.0), || unreachable!("init 在 App::init 里给"), view)
    };
    App::new(spec)
        .on_close_request(|st: &mut State, _tx: &mut Tx| {
            // 用户要的行为：关掉窗口 = 服务器也停。这里只负责"发起"，真正的请求在后台线程里跑。
            let _ = st;
            shutdown_everything();
            CloseResponse::Close
        })
        .init(move || {
            let st = State {
                shared: Arc::clone(&shared_for_state),
                cursor: Arc::clone(&cursor_for_state),
                focus: Arc::clone(&focus_for_state),
                selected: 0,
                hover_rail: None,
                // 默认收起：少一点视觉噪音，把宽度让给控制台
                side_open: std::env::var("MCAUTO_CLIENT_SIDE")
                    .map(|v| v != "closed")
                    .unwrap_or(false),
                rail_open: std::env::var("MCAUTO_CLIENT_RAIL").map(|v| v == "open").unwrap_or(false),
                launch_online: std::env::var("MCAUTO_CLIENT_MODE")
                    .map(|v| v == "online")
                    .unwrap_or(false),
                // 出图/自测时可以用 MCAUTO_CLIENT_TAB=1..9 直接落到某个页签
                tab: std::env::var("MCAUTO_CLIENT_TAB")
                    .ok()
                    .and_then(|v| v.parse::<usize>().ok())
                    .unwrap_or(0),
                seen_stamp: 0,
                seen_selected: usize::MAX,
                seen_tab: usize::MAX,
                static_mode,
                dd_path: TextEdit::new(&datadir_seed()),
                balloon_confirm: false,
            };
            // 页面轮询线程读的是 State.focus；用 MCAUTO_CLIENT_TAB 直接落到某页时没人点过页签，
            // focus 还停在 (0,0) → 轮询器以为在看控制台，永远不拉数据。这里先对齐。
            if let Ok(mut f) = st.focus.lock() {
                *f = (st.tab, st.selected);
            }
            st
        })
        .run();
}
