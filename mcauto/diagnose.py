"""开服体检：把"开不起来 / 连不上 / 卡得离谱"的常见原因逐条查出来，能自动修的直接修。

为什么要有这个模块
------------------
前面那些模块各管一块（java、properties、端口、穿透、mods），但它们都不会主动告诉你
"你这台现在起不来"。用户看到的现象永远只是一个：**点了启动，没有反应**，或者
**朋友说连不上**。真正的成因可能是十几条里任意一条：

* EULA 没同意（启动器把 eula.txt 写成 false，服务器加载完 mod 才拒绝启动）；
* Java 主版本不对（mod 把 java 写成硬依赖，装 27 也报"需要 21 版本"）；
* 端口被别的进程占着（`Address already in use`，一行日志一闪就过）；
* `server-ip` 绑到一个本机不存在的地址（服务器直接起不来）；
* 堆开到 12G 但物理内存只有 8G（起得来，十分钟后 OOM）；
* 没有公网 IP 也没开穿透（服务器跑得好好的，就是外面连不进来）。

所以这个模块做三件事：

1. **体检**：按"启动 → 连通 → 性能 → 内容"四组跑一遍，每条都给"为什么"和"怎么改"；
2. **分级**：`error`（一定开不起来或一定连不上）/ `warn`（能跑但迟早出事）/ `info`（可以更好）；
3. **能自动修的自动修**：改 `server.properties`、写 `eula.txt`、卸掉服务端装不了的 mod，
   这些都是确定性操作；需要用户拍板的（换 Java、开穿透、加内存条）只给建议，不动手。

刻意的取舍：**不猜**。拿不到的信息就标 `info` 并说"查不到"，绝不用一个默认值糊过去假装
检查过了——体检报告最怕的就是"你啥都正常"，然后开不起来。
"""

from __future__ import annotations

import os
import re
import shutil
import socket
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from . import java as java_mod
from . import manager, mods as mods_mod, tools, tunnel, tuning, worlds
from .config import Settings, docs_mode


def _props(inst: manager.Instance) -> dict[str, str]:
    """读 server.properties。不用 Instance 上的方法是因为体检要能读"还没被 mcauto 认领"的目录。"""
    try:
        return manager.read_properties(Path(inst.path) / "server.properties")
    except OSError:
        return {}

# 报告本身不带时间会让人分不清"现在的问题"还是"上周的"
LEVEL_ORDER = {"error": 0, "warn": 1, "info": 2, "ok": 3}

# 日志里这些模式基本能一句话定位死因。顺序有意义：先匹配到哪条就用哪条。
_LOG_PATTERNS: tuple[tuple[str, str, str], ...] = (
    (r"Address already in use|Failed to bind to port|Cannot assign requested address",
     "error", "端口被占用或被系统保留，服务器绑不上。换一个端口，或先关掉占着它的程序。"),
    (r"UnsupportedClassVersionError|class file version (\d+)",
     "error", "Java 版本太低（或太高）跑不了这个服务端，按它要求的版本换 JDK。"),
    (r"OutOfMemoryError: Metaspace|OutOfMemoryError: Java heap space|There is insufficient memory",
     "error", "内存不够：堆给小了，或者宿主机内存被别的进程吃光。"),
    (r"Incompatible mod set|Missing or unsupported mandatory dependencies|requires .* which is missing",
     "error", "mod 之间有硬依赖缺失或版本不匹配，按提示补/删对应的 mod。"),
    (r"The following mods were not found|Mod .* requires .* of minecraft",
     "error", "某个 mod 要求的 MC 版本与当前服务端不一致。"),
    (r"Mixin apply failed|Mixin transformation of .* failed",
     "error", "Mixin 注入失败，通常是 mod 与加载器/其它 mod 冲突。"),
    (r"Invalid or corrupt jarfile",
     "error", "服务端 jar 不完整（下载中断或被覆盖），重新装一次服务端版本。"),
    (r"java\.lang\.NoClassDefFoundError|java\.lang\.ClassNotFoundException",
     "error", "少了一个库：插件/服务端 jar 与依赖版本对不上。"),
    (r"Failed to load eula\.txt|You need to agree to the EULA",
     "error", "EULA 没同意，服务器拒绝启动。"),
)

_CRASH_HINT = {
    "OutOfMemoryError": "崩溃报告里是 OOM：把堆调大，或把 view-distance 降下来。",
    "UnsupportedClassVersion": "崩溃报告里是 class version：Java 主版本不对。",
    "Mixin": "崩溃报告指向 Mixin：按报告里点名的 mod 逐个停用来定位。",
}


def _parse_size(text: str) -> int:
    """把 `4G` / `4096M` / `2048` 解析成 MB。解析不了就当 0（后面会当成"没设"）。"""
    t = str(text or "").strip().upper()
    m = re.match(r"^([0-9]+(?:\.[0-9]+)?)\s*([GMK]?)", t)
    if not m:
        return 0
    value = float(m.group(1))
    unit = m.group(2)
    if unit == "G":
        return int(value * 1024)
    if unit == "K":
        return int(value / 1024)
    return int(value)


@dataclass
class Finding:
    """一条体检结论。`fix` 非空且 `auto` 为真时，前端可以给一个"一键修"的按钮。"""

    id: str
    group: str            # start / net / perf / content
    level: str            # error / warn / info / ok
    title: str
    detail: str = ""
    fix: str = ""         # 给人看的修法
    auto: str = ""        # 自动修的动作名（空 = 不能自动修）
    path: str = ""        # 出问题的文件/目录，方便用户自己去看

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "group": self.group, "level": self.level,
            "title": self.title, "detail": self.detail,
            "fix": self.fix, "auto": self.auto, "path": self.path,
        }


@dataclass
class Report:
    name: str
    at: str
    items: list[Finding] = field(default_factory=list)

    @property
    def errors(self) -> list[Finding]:
        return [f for f in self.items if f.level == "error"]

    @property
    def warns(self) -> list[Finding]:
        return [f for f in self.items if f.level == "warn"]

    def score(self) -> int:
        """0–100。扣分刻意重：一个 error 就掉 25，因为"开不起来"没有 80 分。"""
        return max(0, 100 - len(self.errors) * 25 - len(self.warns) * 7)

    def summary(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "at": self.at,
            "score": self.score(),
            "errors": len(self.errors),
            "warns": len(self.warns),
            "infos": len([f for f in self.items if f.level == "info"]),
            "ok": len([f for f in self.items if f.level == "ok"]),
            "items": sorted((f.as_dict() for f in self.items),
                            key=lambda d: (LEVEL_ORDER.get(d["level"], 9), d["group"])),
        }


def _add(rep: Report, f: Finding) -> None:
    rep.items.append(f)


def _logs_text(inst: manager.Instance, limit: int = 400) -> str:
    """最近的控制台日志（供正则扫）。崩溃报告单独读，见 `_crash_text`。

    只取**最后一次启动之后**的部分：`mcauto-console.log` 是跨运行追加的，
    把上周那次"忘了同意 EULA"翻出来当今天的问题，体检报告就成了狼来了。
    """
    parts: list[str] = []
    for name in ("logs/latest.log", "logs/mcauto-console.log"):
        p = Path(inst.path) / name
        try:
            with p.open("rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - 512 * 1024))
                text = fh.read().decode("utf-8", "replace")
        except OSError:
            continue
        if "mcauto-console" in name:
            # 启动分隔行长这样：===== 2026-11-30T05:00:00 mcauto 启动 =====
            marks = [m.start() for m in re.finditer(r"=====[^\n]*mcauto 启动(?: foreground)? =====", text)]
            if marks:
                text = text[marks[-1]:]
        parts.append(text)
    return "\n".join(parts[-limit:])


def _crash_text(inst: manager.Instance) -> str:
    """最新一份崩溃报告。没有就返回空串——别拿普通日志当崩溃报告用。"""
    crash = Path(inst.path) / "crash-reports"
    if not crash.is_dir():
        return ""
    files = sorted(crash.glob("crash-*.txt"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not files:
        return ""
    try:
        return files[0].read_text(encoding="utf-8", errors="replace")[:CRASH_BYTES]
    except OSError:
        return ""


CRASH_BYTES = 200_000

# 这几条即使出现在 WARN/INFO 行里也当真：它们本身就是"已经发生"的措辞
_ALWAYS_FATAL = (
    "address already in use",
    "failed to bind",
    "unsupportedclassversionerror",
    "outofmemoryerror",
    "invalid or corrupt jarfile",
    "you need to agree to the eula",
)


def _has_fatal_line(text: str, pattern: str) -> str:
    """在日志里找 pattern，但只认 ERROR/FATAL 级别或那几条自证致命的关键词。

    为什么不能全信 WARN：整合包里的 mod 会故意给"它没装的其它 mod"打 mixin，
    加载器会打一行 `WARN: Error loading class ... ClassNotFoundException` 并且
    **明说可以忽略**（Cobblemon 对 Adorn 就是这样）。把这种当成致命错误，
    体检报告就变成了噪音。
    """
    rx = re.compile(pattern, re.IGNORECASE)
    for line in text.splitlines():
        if not rx.search(line):
            continue
        low = line.lower()
        if any(k in low for k in _ALWAYS_FATAL):
            return line.strip()
        if "ERROR" in line or "FATAL" in line or "Exception in thread" in line:
            return line.strip()
    return ""


def _check_start(rep: Report, inst: manager.Instance, settings: Settings) -> None:
    meta = inst.meta
    # 1) EULA
    eula = Path(inst.path) / "eula.txt"
    agreed = bool(meta.eula_accepted)
    if eula.is_file():
        try:
            agreed = agreed or "eula=true" in eula.read_text(encoding="utf-8", errors="replace").replace(" ", "").lower()
        except OSError:
            pass
    if not agreed:
        _add(rep, Finding(
            id="eula", group="start", level="error",
            title="Minecraft EULA 还没同意，服务器会拒绝启动",
            detail="日志最后一行的典型样子是 `You need to agree to the EULA in order to run the server.`",
            fix="同意 EULA（https://aka.ms/MinecraftEULA）后写 eula.txt。",
            auto="eula", path=str(eula)))
    else:
        _add(rep, Finding(id="eula", group="start", level="ok", title="EULA 已同意"))

    # 2) Java：版本要"正好"，高了也会被 mod 拒绝
    need = java_mod.required_java(meta.minecraft)
    java_path = Path(meta.java or "")
    if not meta.java or not java_path.is_file():
        got = java_mod.find_java(settings, need, exact=True)
        _add(rep, Finding(
            id="java", group="start", level="error",
            title=f"找不到可用的 Java {need}",
            detail=f"记录的 Java 路径是 `{meta.java or '(空)'}`，文件不存在。",
            fix=f"装一个 Java {need}（面板会从 Adoptium 下 Temurin），或让 mcauto 重新挑。",
            auto="java", path=meta.java or ""))
    else:
        major = java_mod.java_major(java_path)
        if major is None:
            _add(rep, Finding(id="java", group="start", level="error",
                              title="Java 可执行文件跑不起来", path=str(java_path),
                              detail=f"`{java_path}` 无法执行（权限或文件损坏）。",
                              fix="重新装 JDK。", auto="java"))
        elif major != need:
            # 高了低了都不行：mod 把 java 写成 [21] 这种硬依赖，27 也会被拒
            _add(rep, Finding(
                id="java", group="start", level="error",
                title=f"Java 版本不对：需要 {need}，现在是 {major}",
                detail="mod 对 Java 主版本是硬依赖，装更高的版本同样会被拒绝（日志里会说"
                       "「替换为 21 版本」）。",
                fix=f"换成 Java {need}。", auto="java", path=str(java_path)))
        else:
            _add(rep, Finding(id="java", group="start", level="ok",
                              title=f"Java {major} 正好符合要求"))

    # 3) 端口：跑起来之前被占，就是起不来
    port = int(meta.port or 0)
    if inst.running:
        state = next((p for p in tools.ports(inst) if p["port"] == port), None)
        if state and state.get("state") == "free":
            _add(rep, Finding(id="port", group="net", level="error",
                              title=f"进程在跑，但 {port} 端口没有人监听",
                              detail="服务器可能正在启动，或者绑到了别的地址/端口（看 server-ip）。",
                              fix="看控制台日志里 `Starting Minecraft server on ...` 那一行。"))
        else:
            _add(rep, Finding(id="port", group="net", level="ok",
                              title=f"端口 {port} 正在监听"))
    else:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.4)
            busy = s.connect_ex(("127.0.0.1", port)) == 0
        if busy:
            _add(rep, Finding(
                id="port", group="net", level="error",
                title=f"{port} 端口被别的程序占着",
                detail="启动时会报 `Address already in use`（或者干脆绑不上）。",
                fix="换端口，或先关掉占着它的程序。",
                auto="port_auto", path="server.properties"))
        else:
            _add(rep, Finding(id="port", group="net", level="ok",
                              title=f"端口 {port} 空闲，可以启动"))

    # 4) server.properties 与实例记录是否一致
    props_path = Path(inst.path) / "server.properties"
    props = _props(inst)
    sp_port = props.get("server-port", "")
    if sp_port and str(sp_port) != str(port):
        _add(rep, Finding(
            id="port_sync", group="net", level="error",
            title=f"端口不一致：实例记的是 {port}，server.properties 写的是 {sp_port}",
            detail="面板启动参数与配置文件对不上，玩家会连到没人监听的端口。",
            fix="把 server.properties 的 server-port / rcon.port 对齐到实例记录的端口。",
            auto="port_sync", path=str(props_path)))

    # 5) server-ip 绑到本机不存在的地址 → 直接起不来
    sip = (props.get("server-ip") or "").strip()
    if sip and sip not in ("0.0.0.0", "*"):
        host = tunnel.detect(probe_public=False)
        locals_ = {host.get("lan_ip"), "127.0.0.1", "localhost"}
        if sip not in locals_:
            _add(rep, Finding(
                id="server_ip", group="net", level="error",
                title=f"server-ip 绑到了本机没有的地址：{sip}",
                detail=f"这台机器的内网地址是 `{host.get('lan_ip') or '(未知)'}`。"
                       "绑不存在的地址会让服务器在读配置阶段就退出。",
                fix="改成 0.0.0.0（所有网卡），或删掉这一行。",
                auto="server_ip", path=str(props_path)))
        elif sip in ("127.0.0.1", "localhost"):
            _add(rep, Finding(
                id="server_ip", group="net", level="warn",
                title="server-ip 绑在 127.0.0.1：只有本机能连",
                detail="局域网里的朋友也连不进来，更别说公网。",
                fix="改成 0.0.0.0。", auto="server_ip", path=str(props_path)))
    else:
        _add(rep, Finding(id="server_ip", group="net", level="ok",
                          title="监听所有网卡（server-ip 没限定地址）"))

    # 6) RCON：面板发命令、拿在线人数都靠它
    if str(props.get("enable-rcon", "")).lower() not in ("true", "1"):
        _add(rep, Finding(
            id="rcon", group="net", level="warn",
            title="RCON 没开：面板发不了命令、拿不到在线人数",
            detail="`enable-rcon=false` 时控制台命令框、玩家列表、TPS 都会失效。",
            fix="打开 enable-rcon 并设一个 rcon.password。",
            auto="rcon", path=str(props_path)))
    elif not (props.get("rcon.password") or "").strip():
        _add(rep, Finding(
            id="rcon", group="net", level="warn",
            title="RCON 开了但没密码：连不上",
            detail="`enable-rcon=true` 而 `rcon.password` 为空时，RCON 会直接关闭认证失败。",
            fix="补一个密码。", auto="rcon", path=str(props_path)))
    else:
        _add(rep, Finding(id="rcon", group="net", level="ok",
                          title=f"RCON 已开（端口 {props.get('rcon.port') or inst.meta.rcon_port}）"))

    # 7) 世界目录
    level_name = worlds.level_name_of(inst)
    world = Path(inst.path) / level_name
    if not (world / "level.dat").is_file():
        _add(rep, Finding(
            id="world", group="start", level="warn",
            title=f"世界 `{level_name}` 里没有 level.dat",
            detail="启动会当成新世界重新生成——如果是搬过来的存档，说明没搬全。",
            fix="确认 level-name 指向正确的目录，或从 backups/ 里还原一份。",
            path=str(world)))

    # 8) 磁盘空间
    usage = shutil.disk_usage(Path(inst.path))
    free_gb = usage.free / (1024 ** 3)
    if free_gb < 2:
        _add(rep, Finding(
            id="disk", group="start", level="error",
            title=f"磁盘只剩 {free_gb:.1f} GB",
            detail="世界存档+备份+日志都在涨，写满会让服务器直接崩。",
            fix="清理 backups/ 或换盘。", path=str(inst.path)))
    elif free_gb < 6:
        _add(rep, Finding(id="disk", group="start", level="warn",
                          title=f"磁盘只剩 {free_gb:.1f} GB，建议留 10 GB 以上"))

    # 9) 上次为什么崩的：日志里找**真**错误行，崩溃报告单独看
    text = _logs_text(inst)
    if text:
        for pattern, level, hint in _LOG_PATTERNS:
            line = _has_fatal_line(text, pattern)
            if line:
                _add(rep, Finding(
                    id="log_fatal", group="start", level=level,
                    title="日志里有致命错误",
                    detail=hint + f"\n原文：`{line[:220]}`",
                    fix="按上面这行去改；改完再启动看日志。",
                    path="logs/latest.log"))
                break
    crash = _crash_text(inst)
    if crash:
        for key, hint in _CRASH_HINT.items():
            if key in crash:
                _add(rep, Finding(id="crash_hint", group="start", level="warn",
                                  title="最近一次崩溃报告指向已知问题", detail=hint,
                                  path="crash-reports/"))
                break


def _check_net(rep: Report, inst: manager.Instance, settings: Settings, *,
               probe_public: bool = True) -> None:
    props = _props(inst)
    port = int(inst.meta.port or 0)

    # 1) 端口号本身合不合法
    if port < 1024:
        _add(rep, Finding(id="port_low", group="net", level="warn",
                          title=f"端口 {port} 在 1024 以下是系统保留段",
                          detail="非管理员权限绑不上，部分系统会直接拒绝。",
                          fix="换到 1024–65535（MC 默认 25565）。"))

    # 2) 有没有公网 IP：这一条决定"外面能不能连进来"
    host = tunnel.detect(probe_public=probe_public)
    public_ip = host.get("public_ip") or ""
    mode = host.get("mode")
    tun = inst.meta.tunnel or {}
    tun_provider = tun.get("provider") or ""
    if public_ip:
        _add(rep, Finding(id="public_ip", group="net", level="ok",
                          title=f"公网出口地址：{public_ip}",
                          detail="能不能被连还要看路由端口映射/安全组；用下面的连通性自检确认。"))
    else:
        _add(rep, Finding(
            id="public_ip", group="net", level="warn",
            title="查不到公网 IPv4：外面的人默认连不进来",
            detail="这台机器在 NAT 后面（或者网络把探测请求挡了）。",
            fix="有云服务器就走安全组放行；家里开服就用「公网」页里的 playit.gg 之类穿透。",
            path=""))

    # 3) 穿透配了但没跑 / 跑了但没地址
    if tun_provider:
        st = tunnel.status(inst)
        if not st.get("alive"):
            _add(rep, Finding(
                id="tunnel", group="net", level="warn",
                title=f"穿透方案已选（{st.get('provider_name') or tun_provider}）但没在运行",
                detail="服务器在跑，外面依然连不进来。",
                fix="到「公网」页点启动穿透。", auto="tunnel_start", path=""))
        elif not st.get("address"):
            _add(rep, Finding(
                id="tunnel", group="net", level="info",
                title="穿透进程在跑，但还没读到对外地址",
                detail="有些方案要等十几秒才打印地址；也可能是参数不对（token/secret）。",
                fix="等一下点刷新，仍没有就看 tunnel.log。", path="logs/tunnel.log"))
        else:
            _add(rep, Finding(id="tunnel", group="net", level="ok",
                              title=f"对外地址：{st.get('address')}"))

    # 4) 局域网可达性：从本机以外的地址试一下自己的端口
    if inst.running:
        lan = host.get("lan_ip") or ""
        if lan and docs_mode():
            # 文档模式的内网 IP 是占位值，去连它只会得到一个假的"连不上"
            _add(rep, Finding(id="lan", group="net", level="info",
                              title=f"内网地址 {lan}:{port}（文档模式：跳过自连探测）"))
        elif lan:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(0.5)
                ok = s.connect_ex((lan, port)) == 0
            if ok:
                _add(rep, Finding(id="lan", group="net", level="ok",
                                  title=f"内网可连：{lan}:{port}"))
            else:
                _add(rep, Finding(
                    id="lan", group="net", level="error",
                    title=f"内网地址 {lan}:{port} 连不上",
                    detail="服务器可能是绑在 127.0.0.1，或被本机防火墙挡住了。",
                    fix="把 server-ip 改成 0.0.0.0；Windows 防火墙放行这个端口。",
                    auto="server_ip", path="server.properties"))

    # 5) 正版验证关掉时的提醒（不拦，但要说）
    if str(props.get("online-mode", "true")).lower() in ("false", "0"):
        _add(rep, Finding(
            id="online_mode", group="net", level="info",
            title="online-mode=false：任何客户端都能用任意名字进服",
            detail="换皮肤/开小号方便，但也意味着谁都能冒名顶替管理员之外的玩家。",
            fix="公开服建议开回 true；确实要开，就给管理员设好密码/白名单。",
            auto="online_mode"))
    return


def _check_perf(rep: Report, inst: manager.Instance, settings: Settings) -> None:
    meta = inst.meta
    props = _props(inst)
    hw = tuning.detect(settings.data_dir)
    heap = _parse_size(meta.memory)
    rec = tuning.heap_mb(hw, share=1)

    # 1) 堆 vs 物理内存
    if heap and heap > hw.ram_mb * 0.7:
        _add(rep, Finding(
            id="heap_big", group="perf", level="error",
            title=f"堆 {heap} MB 超过物理内存的 70%（共 {int(hw.ram_mb)} MB）",
            detail="JVM 拿满之后系统没有余量，轻则疯狂换页，重则整机卡死被 OOM 杀掉。",
            fix=f"建议改成 {rec} MB。", auto="heap", path="mcauto.json"))
    elif heap and heap > rec * 1.15:
        _add(rep, Finding(id="heap_big", group="perf", level="warn",
                          title=f"堆 {heap} MB 偏大（建议 {rec} MB）",
                          detail="堆越大，Full GC 停顿越久；MC 不是堆越大越流畅。",
                          fix=f"改成 {rec} MB。", auto="heap", path="mcauto.json"))
    elif heap and heap < 1024:
        _add(rep, Finding(id="heap_small", group="perf", level="error",
                          title=f"堆只有 {heap} MB，装不下整合包",
                          detail="原版勉强够，带 mod 的包会在启动阶段就 OOM。",
                          fix=f"改成 {rec} MB。", auto="heap", path="mcauto.json"))
    elif heap:
        _add(rep, Finding(id="heap", group="perf", level="ok",
                          title=f"堆 {heap} MB（建议 {rec} MB）"))

    # 2) 视距：低配机器上这是最贵的一项
    try:
        vd = int(props.get("view-distance", 10))
    except (TypeError, ValueError):
        vd = 10
    if hw.cores_physical <= 2 and vd > 6:
        _add(rep, Finding(
            id="view", group="perf", level="warn",
            title=f"{hw.cores_physical} 核机器上 view-distance={vd} 太贵",
            detail="每提升一档视距，区块加载和实体运算都近乎翻倍。",
            fix="降到 6 试试。", auto="view", path="server.properties"))
    elif hw.cores_physical >= 8 and vd <= 4:
        _add(rep, Finding(id="view", group="perf", level="info",
                          title=f"{hw.cores_physical} 核却只给 view-distance={vd}",
                          detail="还有余量，可以给到 8–10，玩家体验更好。",
                          fix="调到 8 或 10。", auto="view_up", path="server.properties"))
    else:
        _add(rep, Finding(id="view", group="perf", level="ok",
                          title=f"view-distance={vd} 与 {hw.cores_physical} 核相称"))

    # 3) 内存条：单条 = 单通道，这是硬件层的天花板
    if hw.ram_mb and hw.ram_mb < 8192:
        _add(rep, Finding(id="ram", group="perf", level="warn",
                          title=f"物理内存只有 {int(hw.ram_mb)} MB",
                          detail="带 mod 的整合包 + 系统本身，8 GB 很快就见底。",
                          fix="加内存；临时办法是把 view-distance 和模拟距离调低。"))
    if len(hw.notes or []) and any("单通道" in n or "一条" in n for n in hw.notes):
        _add(rep, Finding(id="chan", group="perf", level="info",
                          title="内存是单通道", detail="\n".join(hw.notes), fix="再加一条同型号内存条。"))

    # 4) 硬件明显低于这个包的需求
    if hw.cores_physical <= 2 and hw.ram_mb < 6144:
        _add(rep, Finding(
            id="hw", group="perf", level="error",
            title="这台机器跑不动带 mod 的服务端",
            detail=f"{hw.cores_physical} 核 / {int(hw.ram_mb)} MB：启动就会长时间卡在 mod 加载。",
            fix="换更小的包（纯 Paper + 少量插件），或者把服务端放到云服务器上。"))

    # 5) JVM 参数是不是 Aikar 那套
    flags = list((meta.launcher or {}).get("jvm_flags") or [])
    if not any("UseG1GC" in f for f in flags):
        _add(rep, Finding(
            id="jvm", group="perf", level="warn",
            title="JVM 没用 G1 + Aikar 参数",
            detail="默认参数在 MC 上容易大停顿；`mcauto tune --apply` 会写一套现成的。",
            fix="跑 `mcauto tune <名字> --apply`（面板：设置 → 性能预设）。",
            auto="jvm", path="mcauto.json"))
    else:
        _add(rep, Finding(id="jvm", group="perf", level="ok",
                          title=f"JVM 参数是 G1 + Aikar 那一套（{len(flags)} 条）"))

    # 6) 内存看门狗没开而堆很大
    pol = inst.meta.policy or {}
    if heap and heap >= 6144 and not pol.get("mem_limit_mb"):
        _add(rep, Finding(id="watchdog", group="perf", level="info",
                          title="内存看门狗没开",
                          detail="大堆 + 长跑，泄漏类插件会把整机拖死；开个上限能自动重启。",
                          fix="托管页把「内存超限自动重启」设成物理内存的 80% 左右。",
                          auto="watchdog"))

    # 7) 内存本身的账（堆钉死/配得太大/离堆内存比堆还多/气球驱动）
    #    这些结论来自 memory.py，只在这里转成 Finding，别在两处各写一遍。
    try:
        from . import memory as memory_mod

        for item in memory_mod.advice(inst):
            _add(rep, Finding(
                id=item["id"], group="perf", level=item["level"],
                title=item["title"], detail=item["detail"], fix=item["fix"],
                auto=item.get("auto") or "",
            ))
    except Exception as exc:  # noqa: BLE001 - 读 jcmd 失败不该让整个体检失败
        _add(rep, Finding(id="memory", group="perf", level="info",
                          title="内存账本读不出来", detail=str(exc)))
    return


def _check_content(rep: Report, inst: manager.Instance, settings: Settings) -> None:
    # 1) 服务端装不了的 mod（client only）——这是"启动就崩"最常见的原因之一
    try:
        scanned = mods_mod.scan(inst, settings)
    except Exception as exc:  # noqa: BLE001 - 体检不能因为一个子检查挂掉
        _add(rep, Finding(id="mods", group="content", level="info",
                          title="mod 清单读不出来", detail=str(exc)))
        return
    bad = []
    for m in scanned.get("mods") or []:
        proj = m.get("project") or {}
        if str(proj.get("server_side") or "") == "unsupported":
            bad.append((m, proj))
    if bad:
        names = "、".join((p.get("title") or m.get("name") or m.get("file")) for m, p in bad[:6])
        _add(rep, Finding(
            id="client_mods", group="content", level="error",
            title=f"{len(bad)} 个 mod 是纯客户端 mod，服务端装不了",
            detail=f"{names}——服务端加载到它们会报错退出。",
            fix="把它们从 mods/ 移走（或在整合包页逐个停用）。",
            auto="client_mods", path="mods"))
    elif scanned.get("count"):
        _add(rep, Finding(id="mods", group="content", level="ok",
                          title=f"{scanned['count']} 个 mod 都能在服务端用"))

    # 2) 加载器与 jar 是否对得上
    loader = (inst.meta.loader or "").lower()
    if loader in ("paper", "purpur") and (Path(inst.path) / "mods").is_dir():
        jars = list((Path(inst.path) / "mods").glob("*.jar"))
        if jars:
            _add(rep, Finding(
                id="loader_mix", group="content", level="warn",
                title=f"Paper 服务端里放了 {len(jars)} 个 mod 的 jar",
                detail="Paper 只认 plugins/ 里的插件，mods/ 里的 fabric/forge mod 不会加载，"
                       "有的还会让启动变慢。",
                fix="确认这些是不是插件；是插件就放 plugins/。", path="mods"))

    # 3) 备份有没有在跑
    pol = inst.meta.policy or {}
    if not pol.get("backup", True):
        _add(rep, Finding(
            id="backup", group="content", level="warn",
            title="自动备份是关着的",
            detail="被熊、区块写坏、误删世界——没备份就只能重开。",
            fix="托管页把自动备份打开（默认 6 小时一份、留 14 份）。",
            auto="backup_off"))
    else:
        bdir = Path(inst.path) / "backups"
        files = sorted(bdir.glob("*.zip"), key=lambda p: p.stat().st_mtime) if bdir.is_dir() else []
        if not files:
            _add(rep, Finding(id="backup", group="content", level="warn",
                              title="还没有任何备份", detail="策略是开着的，但一份都还没生成。",
                              fix="托管页点「立即备份」验一次。", auto="backup_now"))
        else:
            newest = datetime.fromtimestamp(files[-1].stat().st_mtime)
            age_h = (datetime.now() - newest).total_seconds() / 3600
            if age_h > 48:
                _add(rep, Finding(id="backup", group="content", level="warn",
                                  title=f"最近一份备份是 {age_h:.0f} 小时前",
                                  detail=f"`{files[-1].name}`",
                                  fix="检查托管守护进程是否在跑。", path=str(files[-1])))
            else:
                _add(rep, Finding(id="backup", group="content", level="ok",
                                  title=f"{len(files)} 份备份，最近一份 {age_h:.1f} 小时前"))
    return


def run(inst: manager.Instance, settings: Settings, *, probe_public: bool = True) -> Report:
    """跑一遍全部检查，返回报告（不抛异常：单项失败只记 info）。"""
    rep = Report(name=inst.meta.name, at=datetime.now().isoformat(timespec="seconds"))
    checks = (_check_start, _check_net, _check_perf, _check_content)
    for fn in checks:
        try:
            if fn is _check_net:
                fn(rep, inst, settings, probe_public=probe_public)
            else:
                fn(rep, inst, settings)
        except Exception as exc:  # noqa: BLE001
            _add(rep, Finding(id=f"{fn.__name__}_failed", group="start", level="info",
                              title=f"检查 {fn.__name__} 时出错", detail=str(exc)))
    return rep


# ---------------------------------------------------------------- 自动修复

def fix(inst: manager.Instance, settings: Settings, ids: list[str]) -> list[str]:
    """按 id 修。只做确定性操作，改完返回做了什么的清单。"""
    done: list[str] = []
    wanted = set(ids or [])
    props = _props(inst)

    if "eula" in wanted:
        inst.meta.eula_accepted = True
        inst.save()
        inst.prepare_files(accept_eula=True)
        done.append("已同意 EULA（eula.txt → eula=true）")

    if "java" in wanted:
        need = java_mod.required_java(inst.meta.minecraft)
        path = java_mod.require_java(settings, need, exact=True, auto_install=True)
        inst.meta.java = str(path)
        inst.save()
        done.append(f"已切换到 Java {java_mod.java_major(path)}：{path}")

    if "server_ip" in wanted:
        manager.write_properties(Path(inst.path) / "server.properties",
                                 {"server-ip": "0.0.0.0"})
        done.append("server-ip 已改成 0.0.0.0（所有网卡都监听）")

    if "port_sync" in wanted:
        manager.write_properties(Path(inst.path) / "server.properties",
                                 {"server-port": inst.meta.port,
                                  "rcon.port": inst.meta.rcon_port})
        done.append(f"server.properties 的端口已对齐到 {inst.meta.port}")

    if "rcon" in wanted:
        from .manager import random_password
        password = props.get("rcon.password") or random_password()
        manager.write_properties(Path(inst.path) / "server.properties", {
            "enable-rcon": "true", "rcon.port": inst.meta.rcon_port,
            "rcon.password": password,
        })
        if not inst.meta.rcon_password:
            inst.meta.rcon_password = password
            inst.save()
        done.append(f"RCON 已打开（端口 {inst.meta.rcon_port}），密码写进 server.properties")

    if "heap" in wanted:
        hw = tuning.detect(settings.data_dir)
        rec = tuning.heap_mb(hw, share=1)
        inst.meta.memory = f"{rec}M"
        inst.save()
        done.append(f"堆已改成 {rec} MB")

    if "jvm" in wanted:
        inst.meta.launcher = dict(inst.meta.launcher or {})
        inst.meta.launcher["jvm_flags"] = tuning.default_jvm_flags()
        inst.save()
        done.append("JVM 参数已换成 G1 + Aikar 那一套")

    if "view" in wanted:
        manager.write_properties(Path(inst.path) / "server.properties",
                                 {"view-distance": 6, "simulation-distance": 4})
        done.append("view-distance 降到 6、simulation-distance 降到 4")
    if "view_up" in wanted:
        manager.write_properties(Path(inst.path) / "server.properties",
                                 {"view-distance": 8, "simulation-distance": 6})
        done.append("view-distance 提到 8、simulation-distance 提到 6")

    if "online_mode" in wanted:
        manager.write_properties(Path(inst.path) / "server.properties",
                                 {"online-mode": "true"})
        done.append("online-mode 已改回 true")

    if "watchdog" in wanted:
        pol = dict(inst.meta.policy or {})
        hw = tuning.detect(settings.data_dir)
        pol["mem_limit_mb"] = int(hw.ram_mb * 0.8)
        inst.meta.policy = pol
        inst.save()
        done.append(f"内存看门狗上限设为 {int(hw.ram_mb * 0.8)} MB")

    if "tunnel_start" in wanted:
        tun = inst.meta.tunnel or {}
        tunnel.start(inst, tun.get("provider"), tun.get("cfg") or {}, settings)
        done.append("已尝试启动穿透")

    if "backup_off" in wanted:
        pol = dict(inst.meta.policy or {})
        pol["backup"] = True
        inst.meta.policy = pol
        inst.save()
        done.append("自动备份已打开（6 小时一份，留 14 份）")

    if "backup_now" in wanted:
        from . import backup
        path = backup.create(inst, log=lambda *_a, **_k: None, reason="体检后立即备份")
        done.append(f"已生成备份 {path.name}" if path else "备份失败（没有可备份的文件）")

    if "client_mods" in wanted:
        moved = 0
        try:
            scanned = mods_mod.scan(inst, settings)
        except Exception:  # noqa: BLE001
            scanned = {}
        for m in scanned.get("mods") or []:
            if str((m.get("project") or {}).get("server_side") or "") == "unsupported":
                src = Path(inst.path) / "mods" / str(m.get("file") or "")
                if src.is_file():
                    try:
                        src.rename(src.with_suffix(src.suffix + ".client-only"))
                        moved += 1
                    except OSError:
                        pass
        done.append(f"已把 {moved} 个纯客户端 mod 改名成 .client-only（等于停用，随时能改回来）")

    if "memory_elastic" in wanted:
        from . import memory as memory_mod
        done.extend(memory_mod.apply(inst, "elastic", log=lambda *_: None))

    if "port_auto" in wanted:
        # 只找一个能用的端口，不替用户决定要不要换
        for candidate in range(int(inst.meta.port) + 1, int(inst.meta.port) + 40):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(0.25)
                if s.connect_ex(("127.0.0.1", candidate)) != 0:
                    inst.meta.port = candidate
                    inst.meta.rcon_port = candidate + 10
                    inst.save()
                    manager.write_properties(Path(inst.path) / "server.properties",
                                             {"server-port": candidate, "rcon.port": candidate + 10})
                    done.append(f"端口已换成空闲的 {candidate}（RCON {candidate + 10}）")
                    break
        else:
            done.append("附近 40 个端口都被占了，没动")

    return done
