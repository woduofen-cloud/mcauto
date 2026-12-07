//! mcauto 一键开服的图形外壳。
//!
//! 界面是自绘的（Win32 + GDI），配色和面板同一套：深底、紫→青→粉的渐变、
//! 圆角卡片。它自己不实现任何"开服"逻辑——真正的流水线在
//! `mcauto/launcher.py` 里（同一份代码 Linux 上也跑），这个 exe 只做三件事：
//!
//! 1. 让人选「离线（包里的东西）」还是「在线（走镜像拿最新）」；
//! 2. 把 python 那边逐阶段上报的 `stage\tstate\tdetail` 画成进度；
//! 3. 成了就退出（浏览器已经由 python 打开），顺手把自己的内存还给系统。
//!
//! 零依赖：只用系统 DLL，`cargo build --offline` 在没网的 Windows Server 上也能编。

#![windows_subsystem = "windows"]

use std::ffi::c_void;
use std::fs::File;
use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::{Mutex, OnceLock};
use std::thread;

// ---------------------------------------------------------------------------- Win32 类型

type Hwnd = *mut c_void;
type Hdc = *mut c_void;
type Hgdi = *mut c_void;

#[repr(C)]
struct Rect {
    left: i32,
    top: i32,
    right: i32,
    bottom: i32,
}

#[repr(C)]
struct PaintStruct {
    hdc: Hdc,
    erase: i32,
    rc_paint: Rect,
    restore: i32,
    inc_update: i32,
    reserved: [u8; 32],
}

// 渐变不用 msimg32 的 GradientFill：它的 GRADIENT_RECT 是两个 USHORT（4 字节），
// 早先按两个 u32 写导致 GDI 读错下标，顶部彩条和进度条都被画成白线；
// 现在是自己按 1px 竖列 FillRect + 线性插值，不依赖这个 API，也就不需要这两个结构体。

#[repr(C)]
struct Msg {
    hwnd: Hwnd,
    message: u32,
    wparam: usize,
    lparam: isize,
    time: u32,
    pt: [i32; 2],
}

#[repr(C)]
struct WndClassW {
    style: u32,
    lpfn_wnd_proc: Option<unsafe extern "system" fn(Hwnd, u32, usize, isize) -> isize>,
    cls_extra: i32,
    wnd_extra: i32,
    instance: *mut c_void,
    icon: *mut c_void,
    cursor: *mut c_void,
    background: Hgdi,
    menu_name: *const u16,
    class_name: *const u16,
}


#[link(name = "user32")]
extern "system" {
    fn RegisterClassW(class: *const WndClassW) -> u16;
    fn CreateWindowExW(
        ex_style: u32,
        class: *const u16,
        title: *const u16,
        style: u32,
        x: i32,
        y: i32,
        w: i32,
        h: i32,
        parent: Hwnd,
        menu: *mut c_void,
        instance: *mut c_void,
        param: *mut c_void,
    ) -> Hwnd;
    fn DefWindowProcW(hwnd: Hwnd, msg: u32, wp: usize, lp: isize) -> isize;
    fn ShowWindow(hwnd: Hwnd, cmd: i32) -> i32;
    fn UpdateWindow(hwnd: Hwnd);
    fn GetMessageW(msg: *mut Msg, hwnd: Hwnd, min: u32, max: u32) -> i32;
    fn TranslateMessage(msg: *const Msg) -> i32;
    fn DispatchMessageW(msg: *const Msg) -> isize;
    fn PostQuitMessage(code: i32);
    fn PostMessageW(hwnd: Hwnd, msg: u32, wp: usize, lp: isize) -> i32;
    fn BeginPaint(hwnd: Hwnd, ps: *mut PaintStruct) -> Hdc;
    fn EndPaint(hwnd: Hwnd, ps: *const PaintStruct) -> i32;
    fn GetClientRect(hwnd: Hwnd, rc: *mut Rect) -> i32;
    fn InvalidateRect(hwnd: Hwnd, rc: *const Rect, erase: i32) -> i32;
    fn SetTimer(hwnd: Hwnd, id: usize, ms: u32, proc: *mut c_void) -> usize;
    fn KillTimer(hwnd: Hwnd, id: usize) -> i32;
    fn DestroyWindow(hwnd: Hwnd) -> i32;
    fn LoadCursorW(instance: *mut c_void, name: *const u16) -> *mut c_void;
    fn SetProcessDPIAware() -> i32;
    fn GetDC(hwnd: Hwnd) -> Hdc;
    fn ReleaseDC(hwnd: Hwnd, hdc: Hdc) -> i32;
    fn DrawTextW(hdc: Hdc, text: *const u16, len: i32, rc: *mut Rect, flags: u32) -> i32;
    fn GetSystemMetrics(index: i32) -> i32;
}

#[link(name = "gdi32")]
extern "system" {
    fn CreateSolidBrush(color: u32) -> Hgdi;
    fn CreatePen(style: i32, width: i32, color: u32) -> Hgdi;
    fn CreateFontW(
        height: i32,
        width: i32,
        escapement: i32,
        orientation: i32,
        weight: i32,
        italic: u32,
        underline: u32,
        strike: u32,
        charset: u32,
        out_precision: u32,
        clip_precision: u32,
        quality: u32,
        pitch: u32,
        face: *const u16,
    ) -> Hgdi;
    fn SelectObject(hdc: Hdc, obj: Hgdi) -> Hgdi;
    fn DeleteObject(obj: Hgdi) -> i32;
    fn SetTextColor(hdc: Hdc, color: u32) -> u32;
    fn SetBkMode(hdc: Hdc, mode: i32) -> i32;
    fn FillRect(hdc: Hdc, rc: *const Rect, brush: Hgdi) -> i32;
    fn RoundRect(hdc: Hdc, l: i32, t: i32, r: i32, b: i32, w: i32, h: i32) -> i32;
    fn Ellipse(hdc: Hdc, l: i32, t: i32, r: i32, b: i32) -> i32;
    fn CreateRoundRectRgn(l: i32, t: i32, r: i32, b: i32, w: i32, h: i32) -> Hgdi;
    fn SelectClipRgn(hdc: Hdc, rgn: Hgdi) -> i32;
    fn GetDeviceCaps(hdc: Hdc, index: i32) -> i32;
    fn GetStockObject(index: i32) -> Hgdi;
}

#[link(name = "dwmapi")]
extern "system" {
    fn DwmSetWindowAttribute(hwnd: Hwnd, attr: u32, value: *const c_void, size: u32) -> i32;
}

// ---------------------------------------------------------------------------- 常量

const WM_DESTROY: u32 = 0x0002;
const WM_PAINT: u32 = 0x000F;
const WM_TIMER: u32 = 0x0113;
const WM_CLOSE: u32 = 0x0010;
const WM_MOUSEMOVE: u32 = 0x0200;
const WM_LBUTTONDOWN: u32 = 0x0201;
const WM_ERASEBKGND: u32 = 0x0014;
const WM_APP_DONE: u32 = 0x8001;

const WS_OVERLAPPEDWINDOW: u32 = 0x00CF_0000;
const SW_SHOW: i32 = 5;
const CS_HREDRAW: u32 = 0x0002;
const CS_VREDRAW: u32 = 0x0001;
const IDC_ARROW: usize = 32512;
const DT_LEFT: u32 = 0x0000;
const DT_SINGLELINE: u32 = 0x0020;
const DT_VCENTER: u32 = 0x0004;
const DT_CENTER: u32 = 0x0000_0001;
const DT_RIGHT: u32 = 0x0002;
const DT_WORDBREAK: u32 = 0x0010;
const LOGPIXELSX: i32 = 88;
// GetStockObject 的索引：5 = NULL_BRUSH(HOLLOW)，6 = WHITE_PEN，8 = NULL_PEN。
// 以前这里写成 6 并注释成 NULL_BRUSH，结果是每张卡片、进度条都套了一圈白边。
const NULL_PEN: i32 = 8;

// 面板那套配色（COLORREF 是 0x00BBGGRR）
const fn rgb(r: u8, g: u8, b: u8) -> u32 {
    (r as u32) | ((g as u32) << 8) | ((b as u32) << 16)
}
const BG: u32 = rgb(0x0B, 0x0D, 0x17);
const HEADER_BG: u32 = rgb(0x10, 0x12, 0x22);
const CARD: u32 = rgb(0x16, 0x1A, 0x2B);
const CARD_HOVER: u32 = rgb(0x1C, 0x21, 0x38);
const CARD_ON: u32 = rgb(0x22, 0x27, 0x45);
const TRACK: u32 = rgb(0x1A, 0x1E, 0x30);
const TEXT: u32 = rgb(0xE8, 0xE9, 0xF3);
const DIM: u32 = rgb(0x8C, 0x90, 0xA8);
const FAINT: u32 = rgb(0x5A, 0x5F, 0x78);
const PURPLE: u32 = rgb(0x8B, 0x5C, 0xF6);
const CYAN: u32 = rgb(0x22, 0xD3, 0xEE);
const PINK: u32 = rgb(0xF4, 0x72, 0xB6);
const GREEN: u32 = rgb(0x34, 0xD3, 0x99);
const RED: u32 = rgb(0xF8, 0x71, 0x71);

// SetBkMode 的取值（清理死代码时被误删过一次，别再动）
const TRANSPARENT: i32 = 1;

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

// ---------------------------------------------------------------------------- 状态

struct Row {
    state: String,  // wait / run / ok / fail / skip
    detail: String,
}

struct App {
    mode: u8,        // 0 未选，1 离线，2 在线
    hover: i32,      // 0 无，1/2 卡片，3 关闭
    rows: Vec<Row>,
    running: bool,
    finished: bool,
    failed: bool,
    status: String,
    tick: u32,
    port: u16,
}

static APP: OnceLock<Mutex<App>> = OnceLock::new();
static HWND: OnceLock<usize> = OnceLock::new();
static LOG: OnceLock<Mutex<Option<File>>> = OnceLock::new();
static DPI: OnceLock<i32> = OnceLock::new();

fn app() -> &'static Mutex<App> {
    APP.get_or_init(|| {
        Mutex::new(App {
            mode: 0,
            hover: 0,
            rows: STAGES
                .iter()
                .map(|_| Row {
                    state: "wait".to_string(),
                    detail: String::new(),
                })
                .collect(),
            running: false,
            finished: false,
            failed: false,
            status: String::new(),
            tick: 0,
            port: 0,
        })
    })
}

fn dpi() -> i32 {
    *DPI.get_or_init(|| 96)
}

fn px(v: i32) -> i32 {
    v * dpi() / 96
}

fn lerp_color(a: u32, b: u32, t: f32) -> u32 {
    let ch = |c: u32, shift: u32| ((c >> shift) & 0xFF) as f32;
    let mix = |shift: u32| {
        let v = ch(a, shift) + (ch(b, shift) - ch(a, shift)) * t;
        (v.round().clamp(0.0, 255.0) as u32) << shift
    };
    mix(0) | mix(8) | mix(16)
}
fn wide(s: &str) -> Vec<u16> {
    s.encode_utf16().chain(std::iter::once(0)).collect()
}

fn log_line(line: &str) {
    let m = LOG.get_or_init(|| Mutex::new(None));
    if let Ok(mut slot) = m.lock() {
        if slot.is_none() {
            let path = std::env::temp_dir().join("mcauto-launcher.log");
            *slot = File::create(path).ok();
        }
        if let Some(fh) = slot.as_mut() {
            let _ = writeln!(fh, "{line}");
            let _ = fh.flush();
        }
    }
}

// ---------------------------------------------------------------------------- 绘制小工具

struct Gfx {
    hdc: Hdc,
}

impl Gfx {
    unsafe fn rect(&self, rc: &Rect, color: u32) {
        let brush = CreateSolidBrush(color);
        FillRect(self.hdc, rc, brush);
        DeleteObject(brush);
    }

    unsafe fn round(&self, rc: &Rect, radius: i32, fill: u32, border: Option<u32>) {
        let brush = CreateSolidBrush(fill);
        let pen = match border {
            Some(c) => CreatePen(0, px(1), c),
            None => GetStockObject(NULL_PEN),
        };
        let ob = SelectObject(self.hdc, brush);
        let op = SelectObject(self.hdc, pen);
        RoundRect(self.hdc, rc.left, rc.top, rc.right, rc.bottom, radius, radius);
        SelectObject(self.hdc, ob);
        SelectObject(self.hdc, op);
        DeleteObject(brush);
        if border.is_some() {
            DeleteObject(pen);
        }
    }

    /// 横向渐变：自己按 1px 竖条描，不依赖 msimg32 的 TRIVERTEX/GRADIENT_RECT
    /// （那两个结构体曾经把彩条画成白线，干脆不用它）。
    unsafe fn round_gradient(&self, rc: &Rect, radius: i32, stops: &[u32]) {
        if rc.right <= rc.left || rc.bottom <= rc.top || stops.is_empty() {
            return;
        }
        let rgn = if radius > 0 {
            let r = CreateRoundRectRgn(rc.left, rc.top, rc.right + 1, rc.bottom + 1, radius, radius);
            SelectClipRgn(self.hdc, r);
            r
        } else {
            std::ptr::null_mut()
        };
        let span = (rc.right - rc.left).max(1);
        let segments = (stops.len() - 1).max(1) as i32;
        for x in rc.left..rc.right {
            let t = (x - rc.left) as f32 / span as f32 * segments as f32;
            let i = (t.floor() as usize).min(stops.len().saturating_sub(1));
            let j = (i + 1).min(stops.len() - 1);
            let f = (t - i as f32).clamp(0.0, 1.0);
            let color = lerp_color(stops[i], stops[j], f);
            let brush = CreateSolidBrush(color);
            let col = Rect {
                left: x,
                top: rc.top,
                right: x + 1,
                bottom: rc.bottom,
            };
            FillRect(self.hdc, &col, brush);
            DeleteObject(brush);
        }
        if !rgn.is_null() {
            SelectClipRgn(self.hdc, std::ptr::null_mut());
            DeleteObject(rgn);
        }
    }
    unsafe fn text(&self, s: &str, x: i32, y: i32, w: i32, font: Hgdi, color: u32, flags: u32) {
        let old = SelectObject(self.hdc, font);
        SetTextColor(self.hdc, color);
        SetBkMode(self.hdc, TRANSPARENT);
        let mut rc = Rect {
            left: x,
            top: y,
            right: x + w,
            bottom: y + px(30),
        };
        let buf = wide(s);
        DrawTextW(
            self.hdc,
            buf.as_ptr(),
            -1,
            &mut rc,
            flags | DT_SINGLELINE | DT_VCENTER,
        );
        SelectObject(self.hdc, old);
    }

    unsafe fn dot(&self, cx: i32, cy: i32, r: i32, color: u32) {
        let brush = CreateSolidBrush(color);
        let old = SelectObject(self.hdc, brush);
        let pen = GetStockObject(NULL_PEN);
        let op = SelectObject(self.hdc, pen);
        Ellipse(self.hdc, cx - r, cy - r, cx + r, cy + r);
        SelectObject(self.hdc, old);
        SelectObject(self.hdc, op);
        DeleteObject(brush);
    }
}

struct Fonts {
    title: Hgdi,
    body: Hgdi,
    small: Hgdi,
    bold: Hgdi,
}

unsafe fn make_fonts() -> Fonts {
    let face = wide("Microsoft YaHei UI");
    let mk = |h: i32, weight: i32| {
        CreateFontW(
            -px(h),
            0,
            0,
            0,
            weight,
            0,
            0,
            0,
            1,
            0,
            0,
            4,
            0,
            face.as_ptr(),
        )
    };
    Fonts {
        title: mk(26, 700),
        body: mk(14, 400),
        small: mk(12, 400),
        bold: mk(14, 700),
    }
}

// ---------------------------------------------------------------------------- 界面布局

struct Layout {
    header: Rect,
    stripe: Rect,
    card_offline: Rect,
    card_online: Rect,
    list_top: i32,
    progress: Rect,
    status: i32,
    close_btn: Rect,
}

fn layout(w: i32, h: i32) -> Layout {
    let pad = px(26);
    let header_h = px(74);
    let card_top = header_h + px(20);
    let card_h = px(120);
    let gap = px(16);
    let card_w = (w - pad * 2 - gap) / 2;
    let list_top = card_top + card_h + px(26);
    let close_w = px(92);
    let close_h = px(34);
    Layout {
        header: Rect {
            left: 0,
            top: 0,
            right: w,
            bottom: header_h,
        },
        stripe: Rect {
            left: 0,
            top: 0,
            right: w,
            bottom: px(4),
        },
        card_offline: Rect {
            left: pad,
            top: card_top,
            right: pad + card_w,
            bottom: card_top + card_h,
        },
        card_online: Rect {
            left: pad + card_w + gap,
            top: card_top,
            right: w - pad,
            bottom: card_top + card_h,
        },
        list_top,
        progress: Rect {
            left: pad,
            top: h - px(86),
            right: w - pad,
            bottom: h - px(86) + px(6),
        },
        status: h - px(58),
        close_btn: Rect {
            left: w - pad - close_w,
            top: h - px(46),
            right: w - pad,
            bottom: h - px(46) + close_h,
        },
    }
}

unsafe fn paint(hwnd: Hwnd) {
    let mut ps = PaintStruct {
        hdc: std::ptr::null_mut(),
        erase: 0,
        rc_paint: Rect {
            left: 0,
            top: 0,
            right: 0,
            bottom: 0,
        },
        restore: 0,
        inc_update: 0,
        reserved: [0; 32],
    };
    let hdc = BeginPaint(hwnd, &mut ps);
    let mut rc = Rect {
        left: 0,
        top: 0,
        right: 0,
        bottom: 0,
    };
    GetClientRect(hwnd, &mut rc);
    let (w, h) = (rc.right, rc.bottom);
    static SEEN: OnceLock<()> = OnceLock::new();
    // 诊断：把首次绘制时的客户区尺寸和 DPI 写进日志，用来核对布局是否按真实尺寸算的
    SEEN.get_or_init(|| log_line(&format!("client {}x{} dpi {}", w, h, dpi())));
    let l = layout(w, h);
    let g = Gfx { hdc };
    let fonts = make_fonts();

    // 底
    g.rect(
        &Rect {
            left: 0,
            top: 0,
            right: w,
            bottom: h,
        },
        BG,
    );
    g.rect(&l.header, HEADER_BG);
    g.round_gradient(&l.stripe, 0, &[PURPLE, CYAN, PINK]);

    let s = app().lock().unwrap();
    // 标题
    g.text("mcauto", px(26), px(14), px(220), fonts.title, TEXT, DT_LEFT);
    g.text("一键开服", px(150), px(24), px(200), fonts.body, DIM, DT_LEFT);
    let ver = concat!("v", env!("MCAUTO_VERSION"));
    g.text(ver, w - px(120), px(24), px(90), fonts.small, FAINT, DT_RIGHT);

    // 两张来源卡片
    for (idx, (title, sub, rc_card)) in [
        (
            "离线（用包里的东西）",
            "不联网 · vendor 里的 JDK / jar / 轮子",
            &l.card_offline,
        ),
        (
            "在线（走镜像下最新）",
            "CERNET → 清华 → 南大 → 华为 → 官方兜底",
            &l.card_online,
        ),
    ]
    .iter()
    .enumerate()
    {
        let selected = s.mode as usize == idx + 1;
        let hovered = s.hover == idx as i32 + 1;
        let fill = if selected {
            CARD_ON
        } else if hovered && !s.running {
            CARD_HOVER
        } else {
            CARD
        };
        let border = if selected {
            Some(PURPLE)
        } else if hovered && !s.running {
            Some(FAINT)
        } else {
            None
        };
        g.round(rc_card, px(14), fill, border);
        let dot_color = if selected { CYAN } else { FAINT };
        g.dot(rc_card.left + px(22), rc_card.top + px(26), px(4), dot_color);
        g.text(
            title,
            rc_card.left + px(38),
            rc_card.top + px(12),
            rc_card.right - rc_card.left - px(60),
            fonts.bold,
            if selected { TEXT } else { DIM },
            DT_LEFT,
        );
        g.text(
            sub,
            rc_card.left + px(22),
            rc_card.top + px(46),
            rc_card.right - rc_card.left - px(44),
            fonts.small,
            FAINT,
            DT_LEFT | DT_WORDBREAK,
        );
        // 卡片底部补一句"什么时候该用这个"，免得大面积空白
        let hint = if idx == 0 {
            "包里带 vendor 才能用；装完就是完全离线"
        } else {
            "第一次跑要联网，JDK / jar 走国内镜像"
        };
        g.text(
            hint,
            rc_card.left + px(22),
            rc_card.bottom - px(36),
            rc_card.right - rc_card.left - px(44),
            fonts.small,
            FAINT,
            DT_LEFT,
        );
        // 右侧胶囊：选中的写“已选”，没选中的提示可点（跑起来以后就不再提示）
        if selected {
            let pill = Rect {
                left: rc_card.right - px(72),
                top: rc_card.top + px(18),
                right: rc_card.right - px(18),
                bottom: rc_card.top + px(18) + px(26),
            };
            g.round(&pill, px(13), PURPLE, None);
            g.text(
                "已选",
                pill.left,
                pill.top + px(4),
                pill.right - pill.left,
                fonts.small,
                BG,
                DT_CENTER,
            );
        } else if !s.running {
            let pill = Rect {
                left: rc_card.right - px(72),
                top: rc_card.top + px(18),
                right: rc_card.right - px(18),
                bottom: rc_card.top + px(18) + px(26),
            };
            g.round(&pill, px(13), CARD_HOVER, Some(FAINT));
            g.text(
                "点我",
                pill.left,
                pill.top + px(4),
                pill.right - pill.left,
                fonts.small,
                DIM,
                DT_CENTER,
            );
        }
    }

    // 阶段列表
    let mut ok = 0usize;
    for (i, (_id, label)) in STAGES.iter().enumerate() {
        let row = &s.rows[i];
        let y = l.list_top + (i as i32) * px(26);
        let color = match row.state.as_str() {
            "ok" => GREEN,
            "fail" => RED,
            "run" => CYAN,
            "skip" => FAINT,
            _ => FAINT,
        };
        let mark = match row.state.as_str() {
            "ok" => "✓".to_string(),
            "fail" => "✗".to_string(),
            "skip" => "·".to_string(),
            "run" => {
                let frames = ['◐', '◓', '◑', '◒'];
                frames[(s.tick as usize / 2) % 4].to_string()
            }
            _ => "○".to_string(),
        };
        if row.state == "ok" || row.state == "skip" {
            ok += 1;
        }
        g.text(&mark, px(26), y, px(20), fonts.body, color, DT_LEFT);
        g.text(
            label,
            px(50),
            y,
            px(150),
            fonts.body,
            if row.state == "wait" { FAINT } else { TEXT },
            DT_LEFT,
        );
        if !row.detail.is_empty() {
            g.text(
                &row.detail,
                px(200),
                y,
                w - px(226),
                fonts.small,
                if row.state == "fail" { RED } else { DIM },
                DT_LEFT,
            );
        }
    }

    // 进度条
    g.round(&l.progress, px(3), TRACK, None);
    let ratio = ok as f32 / STAGES.len() as f32;
    if ratio > 0.0 {
        let bar = Rect {
            left: l.progress.left,
            top: l.progress.top,
            right: l.progress.left + ((l.progress.right - l.progress.left) as f32 * ratio) as i32,
            bottom: l.progress.bottom,
        };
        if bar.right - bar.left > px(6) {
            g.round_gradient(&bar, px(3), &[PURPLE, CYAN]);
        }
    }

    // 状态行
    let (status_color, status) = if !s.status.is_empty() {
        (if s.failed { RED } else { GREEN }, s.status.clone())
    } else if s.running {
        (CYAN, format!("正在{}…", STAGES[ok.min(STAGES.len() - 1)].1))
    } else {
        (DIM, "选一个来源开始：离线不联网，在线走国内镜像".to_string())
    };
    g.text(&status, px(26), l.status, w - px(200), fonts.small, status_color, DT_LEFT);
    let pct = format!("{}%", (ratio * 100.0).round() as i32);
    g.text(
        &pct,
        w - px(150),
        l.progress.top - px(20),
        px(124),
        fonts.small,
        DIM,
        DT_RIGHT,
    );

    // 关闭按钮
    let hovered = s.hover == 3;
    g.round(
        &l.close_btn,
        px(10),
        if hovered { CARD_HOVER } else { CARD },
        Some(FAINT),
    );
    g.text(
        "关闭",
        l.close_btn.left,
        l.close_btn.top + px(7),
        l.close_btn.right - l.close_btn.left,
        fonts.body,
        DIM,
        DT_CENTER,
    );

    drop(s);
    let _ = fonts;
    EndPaint(hwnd, &ps);
}

// ---------------------------------------------------------------------------- 跑流水线

fn exe_dir() -> PathBuf {
    std::env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(Path::to_path_buf))
        .unwrap_or_else(|| PathBuf::from("."))
}

fn find_python() -> PathBuf {
    if let Ok(custom) = std::env::var("MCAUTO_LAUNCH_PY") {
        return PathBuf::from(custom);
    }
    let bundled = exe_dir().join("vendor").join("py").join("python.exe");
    if bundled.is_file() {
        return bundled;
    }
    PathBuf::from("python")
}

fn start_pipeline(mode: u8, port: u16, hwnd: Hwnd) {
    // *mut c_void 不是 Send，跨线程只带整数过去，用到时再转回来
    let hwnd_raw = hwnd as usize;
    let mode_str = if mode == 2 { "online" } else { "offline" };
    thread::spawn(move || {
        let py = find_python();
        let dir = exe_dir();
        let mut cmd = Command::new(&py);
        // 包内自带的 CPython 带 python3xx._pth，属于隔离模式：PYTHONPATH 无效、
        // sys.path 里只有 python.exe 旁边那几个目录，所以用 -m 找不到 <包目录>\mcauto。
        // 这里显式把包目录塞进 sys.path 再 run_module，双击就能跑，不依赖先装一遍。
        const BOOTSTRAP: &str = "import sys; sys.path.insert(0, sys.argv.pop(1)); import runpy; runpy.run_module('mcauto.launcher', run_name='__main__')";
        cmd.arg("-u")
            .arg("-c")
            .arg(BOOTSTRAP)
            .arg(dir.to_string_lossy().to_string())
            .arg("--mode")
            .arg(mode_str)
            .arg("--port")
            .arg(port.to_string())
            .arg("--format")
            .arg("tsv")
            .current_dir(&dir)
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        if std::env::var("MCAUTO_LAUNCH_NOBROWSER").is_ok() {
            cmd.arg("--no-browser");
        }
        let vendor = dir.join("vendor");
        if vendor.is_dir() {
            cmd.env("MCAUTO_VENDOR", &vendor);
        }
        cmd.env("PYTHONUTF8", "1").env("PYTHONIOENCODING", "utf-8");
        // 临时目录放在包内：VPS 的 /tmp 常常只有几百 MB，Windows 上 TEMP 也可能不可写
        // （不可写时 pip 会直接抛 tempfile 的 FileNotFoundError，报错完全看不出真正原因）
        let tmp = dir.join(".mc-tmp");
        if std::fs::create_dir_all(&tmp).is_ok() && tmp.is_dir() {
            cmd.env("TMP", &tmp).env("TEMP", &tmp).env("TMPDIR", &tmp);
        }
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            cmd.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
        }

        let mut child = match cmd.spawn() {
            Ok(c) => c,
            Err(err) => {
                log_line(&format!("spawn failed: {err}"));
                if let Ok(mut s) = app().lock() {
                    s.running = false;
                    s.finished = true;
                    s.failed = true;
                    s.status = format!("起不来 Python：{err}");
                }
                unsafe { PostMessageW(hwnd_raw as Hwnd, WM_APP_DONE, 0, 0) };
                return;
            }
        };

        // python 自己的 stderr 也接过来，失败时至少要有人话
        let stderr = child.stderr.take();
        if let Some(err) = stderr {
            thread::spawn(move || {
                for line in BufReader::new(err).lines().map_while(Result::ok) {
                    if !line.trim().is_empty() {
                        log_line(&format!("[stderr] {line}"));
                    }
                }
            });
        }

        let mut code = 0;
        if let Some(out) = child.stdout.take() {
            for line in BufReader::new(out).lines().map_while(Result::ok) {
                log_line(&line);
                let mut parts = line.splitn(3, '\t');
                let stage = parts.next().unwrap_or("");
                let state = parts.next().unwrap_or("");
                let detail = parts.next().unwrap_or("");
                if let Ok(mut s) = app().lock() {
                    if stage == "plan" {
                        s.status.clear();
                    } else if stage == "done" {
                        s.status = detail.to_string();
                        s.finished = true;
                        s.failed = state == "fail";
                    } else if let Some(idx) = STAGES.iter().position(|(id, _)| *id == stage) {
                        let row = &mut s.rows[idx];
                        row.state = if state.is_empty() { "run" } else { state }.to_string();
                        row.detail = detail.to_string();
                        if row.state == "fail" {
                            s.status = detail.to_string();
                            s.failed = true;
                            s.finished = true;
                        }
                    }
                }
                unsafe { PostMessageW(hwnd_raw as Hwnd, WM_APP_DONE, 0, 0) };
            }
        }
        if let Ok(status) = child.wait() {
            code = status.code().unwrap_or(0);
        }
        if let Ok(mut s) = app().lock() {
            s.running = false;
            s.finished = true;
            if code != 0 {
                s.failed = true;
                if s.status.is_empty() {
                    s.status = format!("没成功（退出码 {code}），日志：%TEMP%\\mcauto-launcher.log");
                }
            } else if s.status.is_empty() {
                s.status = format!("面板已就绪 http://127.0.0.1:{port}/");
            }
        }
        log_line(&format!("[exit] {code}"));
        unsafe { PostMessageW(hwnd_raw as Hwnd, WM_APP_DONE, 0, 0) };
    });
}

// ---------------------------------------------------------------------------- 窗口过程

unsafe extern "system" fn wnd_proc(hwnd: Hwnd, msg: u32, wp: usize, lp: isize) -> isize {
    match msg {
        WM_PAINT => {
            paint(hwnd);
            0
        }
        WM_ERASEBKGND => 1,
        WM_MOUSEMOVE => {
            let x = (lp & 0xFFFF) as i16 as i32;
            let y = ((lp >> 16) & 0xFFFF) as i16 as i32;
            let mut rc = Rect {
                left: 0,
                top: 0,
                right: 0,
                bottom: 0,
            };
            GetClientRect(hwnd, &mut rc);
            let l = layout(rc.right, rc.bottom);
            let inside = |r: &Rect| x >= r.left && x <= r.right && y >= r.top && y <= r.bottom;
            let hover = if inside(&l.card_offline) {
                1
            } else if inside(&l.card_online) {
                2
            } else if inside(&l.close_btn) {
                3
            } else {
                0
            };
            let mut changed = false;
            if let Ok(mut s) = app().lock() {
                if s.hover != hover {
                    s.hover = hover;
                    changed = true;
                }
            }
            if changed {
                InvalidateRect(hwnd, std::ptr::null(), 0);
            }
            0
        }
        WM_LBUTTONDOWN => {
            let x = (lp & 0xFFFF) as i16 as i32;
            let y = ((lp >> 16) & 0xFFFF) as i16 as i32;
            let mut rc = Rect {
                left: 0,
                top: 0,
                right: 0,
                bottom: 0,
            };
            GetClientRect(hwnd, &mut rc);
            let l = layout(rc.right, rc.bottom);
            let inside = |r: &Rect| x >= r.left && x <= r.right && y >= r.top && y <= r.bottom;
            if inside(&l.close_btn) {
                DestroyWindow(hwnd);
                return 0;
            }
            let picked = if inside(&l.card_offline) {
                1
            } else if inside(&l.card_online) {
                2
            } else {
                0
            };
            if picked > 0 {
                let mut go = false;
                let mut port = 8413;
                if let Ok(mut s) = app().lock() {
                    if !s.running {
                        s.mode = picked;
                        s.running = true;
                        s.finished = false;
                        s.failed = false;
                        s.status.clear();
                        s.rows.iter_mut().for_each(|r| {
                            r.state = "wait".to_string();
                            r.detail.clear();
                        });
                        port = resolve_port();
                        s.port = port;
                        go = true;
                    }
                }
                if go {
                    SetTimer(hwnd, 1, 120, std::ptr::null_mut());
                    start_pipeline(picked, port, hwnd);
                    InvalidateRect(hwnd, std::ptr::null(), 0);
                }
            }
            0
        }
        WM_TIMER => {
            if wp == 1 {
                if let Ok(mut s) = app().lock() {
                    s.tick = s.tick.wrapping_add(1);
                }
                InvalidateRect(hwnd, std::ptr::null(), 0);
            } else if wp == 9 {
                KillTimer(hwnd, 9);
                DestroyWindow(hwnd);
            }
            0
        }
        WM_APP_DONE => {
            let (finished, failed) = {
                let s = app().lock().unwrap();
                (s.finished, s.failed)
            };
            InvalidateRect(hwnd, std::ptr::null(), 0);
            if finished {
                KillTimer(hwnd, 1);
                if std::env::var("MCAUTO_LAUNCH_EXIT_AFTER").is_ok() {
                    SetTimer(hwnd, 9, if failed { 2500 } else { 1200 }, std::ptr::null_mut());
                }
            }
            0
        }
        WM_CLOSE => {
            DestroyWindow(hwnd);
            0
        }
        WM_DESTROY => {
            PostQuitMessage(0);
            0
        }
        _ => DefWindowProcW(hwnd, msg, wp, lp),
    }
}

fn resolve_port() -> u16 {
    std::env::var("MCAUTO_LAUNCH_PORT")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(8413)
}

// ---------------------------------------------------------------------------- 入口

fn main() {
    // 第一行就落日志：双击党看不到控制台，出问题只能靠这个文件
    log_line(&format!("boot: exe={:?} tmp={:?}", std::env::current_exe().ok(), std::env::temp_dir()));
    unsafe {
        SetProcessDPIAware();
        let screen = GetDC(std::ptr::null_mut());
        if !screen.is_null() {
            let d = GetDeviceCaps(screen, LOGPIXELSX);
            if d >= 96 {
                let _ = DPI.set(d);
            }
            ReleaseDC(std::ptr::null_mut(), screen);
        }

        let class_name = wide("mcauto_launcher_wnd");
        let title = wide("mcauto · 一键开服");
        let cursor = LoadCursorW(std::ptr::null_mut(), IDC_ARROW as *const u16);
        let wc = WndClassW {
            style: CS_HREDRAW | CS_VREDRAW,
            lpfn_wnd_proc: Some(wnd_proc),
            cls_extra: 0,
            wnd_extra: 0,
            instance: std::ptr::null_mut(),
            icon: std::ptr::null_mut(),
            cursor,
            background: std::ptr::null_mut(),
            menu_name: std::ptr::null(),
            class_name: class_name.as_ptr(),
        };
        if RegisterClassW(&wc) == 0 {
            return;
        }

        let w = px(780);
        let h = px(600);
        let hwnd = CreateWindowExW(
            0,
            class_name.as_ptr(),
            title.as_ptr(),
            WS_OVERLAPPEDWINDOW & !0x0002_0000 & !0x0001_0000, // 去掉最大/最小化按钮
            i32::MIN,                                              // CW_USEDEFAULT (x)
            i32::MIN,                                              // CW_USEDEFAULT (y)
            w,
            h,
            std::ptr::null_mut(),
            std::ptr::null_mut(),
            std::ptr::null_mut(),
            std::ptr::null_mut(),
        );
        if hwnd.is_null() {
            return;
        }
        let _ = HWND.set(hwnd as usize);

        // 深色标题栏（Windows 10 1903+ / 11 支持，失败就让系统自己决定）
        let dark: i32 = 1;
        DwmSetWindowAttribute(
            hwnd,
            20,
            &dark as *const i32 as *const c_void,
            std::mem::size_of::<i32>() as u32,
        );

        ShowWindow(hwnd, SW_SHOW);
        UpdateWindow(hwnd);

        // 自动化测试用：给了 MCAUTO_LAUNCH_MODE 就直接跑，不等点
        if let Ok(mode) = std::env::var("MCAUTO_LAUNCH_MODE") {
            let port = resolve_port();
            let picked = if mode == "online" { 2 } else { 1 };
            if let Ok(mut s) = app().lock() {
                s.mode = picked;
                s.running = true;
                s.port = port;
            }
            SetTimer(hwnd, 1, 120, std::ptr::null_mut());
            start_pipeline(picked, port, hwnd);
        }

        let _ = GetSystemMetrics(0);
        let mut msg: Msg = std::mem::zeroed();
        while GetMessageW(&mut msg, std::ptr::null_mut(), 0, 0) > 0 {
            TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }
    }
}
