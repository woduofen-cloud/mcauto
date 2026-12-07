"""服务器实例的生命周期：建、启、停、看日志、发命令.

一个实例就是 ``servers/<name>/`` 一个标准服务端目录，外加一个
``mcauto.json`` 记录"这个目录是谁装的、用什么启动"。删掉 ``mcauto.json``
不影响服务器运行，只是本工具就不知道该怎么起了。

启动方式刻意做成"生成 argv 再 Popen"，而不是拼一坨 shell 字符串：
端口、内存、附加参数都能安全地传，路径带空格也不会炸。
"""

from __future__ import annotations

import json
import os
import random
import re
import signal
import string
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from . import crash, rcon
from .config import Settings, safe_name
from .loaders import Launcher

META_NAME = "mcauto.json"
PID_NAME = "mcauto.pid"
# 手动停止的标记；见 Instance.stop_marker 的说明
STOP_MARKER = "mcauto.stopped"
CONSOLE_LOG = Path("logs") / "mcauto-console.log"
# 控制台日志超过这个大小就在下次启动时挪走。Minecraft 一个整合包一小时能写
# 几十 MB，长期不轮转会把磁盘吃光，而这个文件本身只有排查时才看
CONSOLE_ROTATE_MB = 40
READY_RE = re.compile(r"Done \([0-9.]+s\)!|For help, type")


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


# ---------------------------------------------------------------- 进程探活


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


# ---------------------------------------------------------------- server.properties


_PROP_UNESCAPE = {
    "t": "\t",
    "n": "\n",
    "r": "\r",
    "f": "\f",
    ":": ":",
    "=": "=",
    "\\": "\\",
    " ": " ",
    "#": "#",
    "!": "!",
}


def _prop_unescape(text: str) -> str:
    """按 ``java.util.Properties`` 的规则解转义。

    这不是"顺手多写几行"——不解析的话 ``level-type=minecraft\\:normal`` 会原样
    出现在面板上，用户改别的键时把这一坨再写回去，看着像坏数据。
    """
    if "\\" not in text:
        return text
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch != "\\" or i + 1 >= n:
            out.append(ch)
            i += 1
            continue
        nxt = text[i + 1]
        if nxt == "u" and i + 6 <= n:
            hex_part = text[i + 2 : i + 6]
            try:
                out.append(chr(int(hex_part, 16)))
                i += 6
                continue
            except ValueError:
                out.append(ch)
                i += 1
                continue
        out.append(_PROP_UNESCAPE.get(nxt, nxt))
        i += 2
    return "".join(out)


def _prop_escape(value: str) -> str:
    """反过来：Java 的 properties 是 ISO-8859-1 + ``\\uXXXX``，不能直接写 UTF-8。

    直接写 UTF-8 的 ``motd=中文`` 服务端会按 latin-1 解码成乱码，
    所以 ASCII 之外的一律转成 ``\\uXXXX``。
    """
    out: list[str] = []
    for ch in value:
        code = ord(ch)
        if ch == "\\":
            out.append("\\\\")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif code < 0x20 or 0x7F <= code <= 0xA0:
            out.append(f"\\u{code:04x}")
        elif code > 0xFF:
            out.append(f"\\u{code:04x}")
        else:
            out.append(ch)
    return "".join(out)


def read_properties(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for line in _read_prop_lines(path):
        line = line.strip()
        if not line or line[0] in "#!" or "=" not in line:
            continue
        key, _, value = line.partition("=")
        out[key.strip()] = _prop_unescape(value.strip())
    return out


def _read_prop_lines(path: Path) -> list[str]:
    """读 server.properties，自动判断编码。

    这件事有个坑：Java 的 ``Properties`` 经典实现按 ISO-8859-1 读，但现代
    Minecraft（1.18 之后）自己用 UTF-8 写这个文件。实测 1.21.1 关服后
    ``motd`` 里就是裸 UTF-8 字节。所以先按 UTF-8 严格解，失败再退回 latin-1，
    两个方向都不会把用户的中文读成乱码。
    """
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("latin-1", "replace")
    return text.splitlines()


def write_properties(path: Path, updates: dict[str, Any]) -> dict[str, str]:
    """就地更新，保留原有顺序和注释。

    写入一律用 UTF-8、并且把非 ASCII 转成 ``\\uXXXX``：转义后的内容全是 ASCII，
    无论服务端按 UTF-8 还是 ISO-8859-1 解码都能读对，老版本也不会坏。
    """
    lines = _read_prop_lines(path) if path.is_file() else []
    current = read_properties(path)
    seen: set[str] = set()
    out_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and stripped[0] not in "#!" and "=" in stripped:
            key = stripped.partition("=")[0].strip()
            if key in updates:
                out_lines.append(f"{key}={_prop_escape(str(updates[key]))}")
                seen.add(key)
                continue
        out_lines.append(line)
    for key, value in updates.items():
        if key not in seen:
            out_lines.append(f"{key}={_prop_escape(str(value))}")
    if not out_lines:
        out_lines = ["# Minecraft server properties"]
    path.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
    current.update({k: str(v) for k, v in updates.items()})
    return current


def random_password(length: int = 16) -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(random.SystemRandom().choice(alphabet) for _ in range(length))


def _free_port(start: int, *, span: int = 200) -> int:
    """从 ``start`` 往后找第一个空着的本机端口（TCP 连得上就是被占）。

    只用来给"端口被占用"那个诊断收尾，所以不追求严谨：连不上就算空。
    """
    import socket

    for port in range(start, min(start + span, 65535)):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.2)
            try:
                if sock.connect_ex(("127.0.0.1", port)) != 0:
                    return port
            except OSError:
                return port
    return start


def _phys_mb() -> int | None:
    """物理内存（MB）。诊断"堆是不是给得太大"要用，拿不到就算了。"""
    try:
        from . import stats as stats_mod

        total = stats_mod.system_stats().mem_total_mb
        return int(total) if total else None
    except Exception:  # noqa: BLE001 - 诊断功能不该反过来把启动搞坏
        return None


def _spawn_watcher(inst: "Instance", proc: "subprocess.Popen[bytes]", offset: int) -> None:
    """后台盯着刚起的这个进程：它要是很快退出，就把失败原因判出来存到实例上。

    超时（还活着）就安静退出——正常运行的服务器不该被这个线程碰。
    用户手动停止会留 ``mcauto.stopped`` 标记，那种退出不叫崩溃，跳过。
    """

    def run() -> None:
        try:
            proc.wait(timeout=180)
        except subprocess.TimeoutExpired:
            return
        except Exception:  # noqa: BLE001
            return
        if inst.stop_marker.exists():
            return
        try:
            inst.explain_failure(offset)
        except Exception:  # noqa: BLE001 - 诊断自己出错不能连累别的
            return

    threading.Thread(target=run, name=f"mcauto-watch-{inst.meta.name}", daemon=True).start()


# ---------------------------------------------------------------- 实例


@dataclass
class InstanceMeta:
    name: str
    pack_slug: str = ""
    pack_title: str = ""
    pack_version_id: str = ""
    pack_version_number: str = ""
    minecraft: str = ""
    loader: str = ""
    loader_version: str = ""
    java: str = ""
    memory: str = "4G"
    # 堆模式：pinned = -Xms == -Xmx（Aikar 建议，TPS 稳、内存不还）；
    # elastic = -Xms 只给 25%，空闲时 G1 把 region 还给系统。见 memory.py。
    memory_mode: str = "pinned"
    port: int = 25565
    rcon_port: int = 25575
    rcon_password: str = ""
    # 同意 EULA 这件事记在实例上：安装时用 --accept-eula 同意过，
    # 之后每次 start 就不该再把它改回 false（否则服务器直接拒绝启动）。
    eula_accepted: bool = False
    # 托管策略（自动重启/定时重启/自动备份…）。存这里而不是全局配置，
    # 是为了"跟着实例走"：换机器、拷目录，规则一起搬过去。
    policy: dict[str, Any] = field(default_factory=dict)
    # 公网方式（穿透方案 + 配置）。和 policy 一样跟着实例走：每个服可能用不同方案，
    # 而且 token 之类的东西不该塞进全局 config.json 到处飘。
    tunnel: dict[str, Any] = field(default_factory=dict)
    launcher: dict[str, Any] = field(default_factory=dict)
    # 上一次启动失败的原因（crash.py 认出来的），面板的"上次启动失败"卡片读它。
    # 存下来的理由：进程退出的瞬间日志还在，但用户往往是过一会儿才回来看。
    last_crash: dict[str, Any] = field(default_factory=dict)
    created: str = field(default_factory=_now)
    updated: str = field(default_factory=_now)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "InstanceMeta":
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in raw.items() if k in known})

    def to_launcher(self) -> Launcher:
        return Launcher(
            kind=self.launcher.get("kind", self.loader or "vanilla"),
            version=self.launcher.get("version", self.loader_version or self.minecraft),
            args=list(self.launcher.get("args") or []),
            jvm_flags=list(self.launcher.get("jvm_flags") or []),
            notes=list(self.launcher.get("notes") or []),
        )


class Instance:
    def __init__(self, path: Path, meta: InstanceMeta, settings: Settings) -> None:
        self.path = path
        self.meta = meta
        self.settings = settings

    # -- 读写 ---------------------------------------------------------
    @classmethod
    def load(cls, path: Path, settings: Settings) -> "Instance":
        meta_path = path / META_NAME
        if not meta_path.is_file():
            raise FileNotFoundError(f"{path} 里没有 {META_NAME}，不是一个 mcauto 实例")
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
        return cls(path, InstanceMeta.from_dict(raw), settings)

    def save(self) -> None:
        self.meta.updated = _now()
        (self.path / META_NAME).write_text(
            json.dumps(asdict(self.meta), indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )

    @classmethod
    def create(cls, path: Path, meta: InstanceMeta, settings: Settings) -> "Instance":
        path.mkdir(parents=True, exist_ok=True)
        inst = cls(path, meta, settings)
        inst.save()
        return inst

    # -- 路径 ---------------------------------------------------------
    @property
    def pid_path(self) -> Path:
        return self.path / PID_NAME

    @property
    def stop_marker(self) -> Path:
        """``mcauto.stopped``：上次是"被停止"而不是"崩了"。

        守护进程靠它区分两种情况——只有它存在才算手动停止，才不去自动重启。
        ``start()`` 会删掉它，所以它天然表示"最后一次动作是 stop"。
        """
        return self.path / STOP_MARKER

    @property
    def backup_dir(self) -> Path:
        return self.path / "backups"

    @property
    def console_log(self) -> Path:
        return self.path / CONSOLE_LOG

    @property
    def mc_log(self) -> Path:
        return self.path / "logs" / "latest.log"

    # -- 进程 ---------------------------------------------------------
    def pid(self) -> int | None:
        if not self.pid_path.is_file():
            return None
        try:
            pid = int(self.pid_path.read_text(encoding="utf-8").strip())
        except (ValueError, OSError):
            return None
        return pid if pid_alive(pid) else None

    @property
    def running(self) -> bool:
        return self.pid() is not None

    def command(self, *, extra_jvm: list[str] | None = None) -> list[str]:
        launcher = self.meta.to_launcher()
        if not launcher.args:
            raise RuntimeError(f"{self.meta.name} 的启动参数为空，可能安装没完成")
        java = self.meta.java or "java"
        return launcher.command(java, self.meta.memory, extra=extra_jvm, elastic=self.meta.memory_mode == "elastic")

    def fix_java(self, *, log=print) -> Path:
        """确保 meta.java 指向的 java 还在，且主版本正好是 MC 要的那个。

        为什么不是"能用就行"：mod 会把 Java 主版本写成硬依赖，
        装 27 去跑要 21 的包，Fabric 会直接拒绝启动。
        所以实例每次启动都重新对一遍，JDK 被删了也能自动补回来。
        """
        from . import java as java_mod

        want = java_mod.required_java(self.meta.minecraft)
        current = Path(self.meta.java) if self.meta.java else None
        if current is not None and current.is_file():
            if java_mod.java_major(current) == want:
                return current
        try:
            exe, major = java_mod.require_java(
                self.settings, want, exact=True, auto_install=True, log=log
            )
        except (RuntimeError, OSError) as exc:
            if current is not None and current.is_file():
                log(f"  找不到 Java {want}（{exc}），继续用 {current}")
                return current
            raise
        if str(exe) != (self.meta.java or ""):
            log(f"  改用 Java {major}: {exe}")
            self.meta.java = str(exe)
            self.save()
        return exe

    def prepare_files(self, *, accept_eula: bool | None = None) -> None:
        """写 eula.txt 和 server.properties。

        EULA 一旦同意就永久留档（``meta.eula_accepted``）：老版本这里用
        ``accept_eula=False`` 直接把安装时同意过的 eula.txt 覆盖回 false，
        服务器于是在加载完 mod 之后拒绝启动，报的却是"EULA 没同意"这种无关的字。
        """
        accept = bool(
            self.meta.eula_accepted or self.settings.accept_eula or accept_eula
        )
        eula = self.path / "eula.txt"
        # 已经在文件里写过 eula=true 的，不要再写回 false：
        # 老服务器（1.2 之前装的）没有 meta.eula_accepted 字段，从面板点启动时
        # accept 是 False，一写就把人家同意过的 EULA 撤回了，服务器加载完 mod 才
        # 报 "You need to agree to the EULA"。
        # 注释一律用英文 ASCII：eula.txt 由 Properties 读取（按 ISO-8859-1），
        # 写中文注释只会让各种编辑器里看到乱码，还会让人怀疑文件被写坏了。
        header = (
            "# Generated by mcauto\n"
            f"# eula=true means you accept https://aka.ms/MinecraftEULA\n"
        )
        if accept or not eula.is_file():
            eula.write_text(header + f"eula={'true' if accept else 'false'}\n", encoding="utf-8")
        elif not self.meta.eula_accepted:
            # 文件里已经是 true 了，就把它记进 meta，下次启动不用再问
            try:
                text = eula.read_text(encoding="utf-8", errors="replace")
            except OSError:
                text = ""
            if "eula=true" in text.replace(" ", "").lower():
                self.meta.eula_accepted = True
                self.save()

        props = self.path / "server.properties"
        # 这里分两类键：
        #   * mcauto 自己拥有的（端口、RCON）必须强制同步，否则面板连不上服务器；
        #   * 其它的（motd、视距、人数……）只在文件里还没有时才写默认值。
        # 早先版本无脑覆盖全部，结果用户在面板上改好的 MOTD 一重启就被打回
        # "mcauto"——玩家真的会遇到，所以这里必须区分开。
        current = read_properties(props) if props.is_file() else {}
        updates: dict[str, Any] = {
            "server-port": self.meta.port,
            "enable-rcon": "true"
            if (self.settings.rcon_enabled and self.meta.rcon_password)
            else "false",
        }
        if self.meta.rcon_password:
            updates["rcon.port"] = self.meta.rcon_port
            updates["rcon.password"] = self.meta.rcon_password

        defaults: dict[str, Any] = {
            "motd": self.settings.motd,
            "online-mode": "true" if self.settings.online_mode else "false",
            "view-distance": self.settings.view_distance,
            "simulation-distance": self.settings.simulation_distance,
            "max-players": self.settings.max_players,
        }
        for key, value in defaults.items():
            if key not in current:
                updates[key] = value

        write_properties(props, updates)

    def _rotate_console(self) -> None:
        """控制台日志太大就在启动前挪走。

        只在启动前做：Windows 上服务器进程持有这个文件的写句柄，运行中改名会
        ``WinError 32``（另一个程序正在使用此文件）。启动前换掉是安全的，因为
        这时候上一个进程已经不在了。
        """
        try:
            size = self.console_log.stat().st_size
        except OSError:
            return
        if size < CONSOLE_ROTATE_MB * 1024 * 1024:
            return
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        target = self.console_log.with_name(f"mcauto-console-{stamp}.log")
        try:
            os.replace(self.console_log, target)
        except OSError:
            return
        # 只留最近 5 份轮转日志
        olds = sorted(self.console_log.parent.glob("mcauto-console-*.log"))
        for old in olds[:-5]:
            try:
                old.unlink()
            except OSError:
                pass

    def start(
        self,
        *,
        foreground: bool = False,
        accept_eula: bool | None = None,
        wait_ready: bool = True,
        ready_timeout: float = 300.0,
        echo: bool = True,
        watch: bool = False,
    ) -> int:
        if self.running:
            raise RuntimeError(f"{self.meta.name} 已经在运行 (pid {self.pid()})")
        if echo:
            self.fix_java(log=print)
        else:
            self.fix_java(log=lambda _m: None)
        if accept_eula and not self.meta.eula_accepted:
            self.meta.eula_accepted = True
            self.save()
        self.prepare_files(accept_eula=accept_eula)
        if not (self.meta.eula_accepted or self.settings.accept_eula or accept_eula):
            print(
                "  [warn] 还没同意 Minecraft EULA，服务器启动后会立刻退出；"
                "确认同意请加 --accept-eula"
            )
        self.console_log.parent.mkdir(parents=True, exist_ok=True)
        self._rotate_console()
        # 一开始启动就撤掉"已停止"标记：否则守护进程会一直以为我们还在停它
        self.stop_marker.unlink(missing_ok=True)
        argv = self.command()
        if echo:
            print(f"  启动: {' '.join(argv)}")

        env = dict(os.environ)
        env.setdefault("JAVA_TOOL_OPTIONS", "")
        env.pop("JAVA_TOOL_OPTIONS", None)

        log_handle = self.console_log.open("ab")
        # Mark the launch and which stream contains the JVM output for the independent monitor.
        stamp = datetime.now(timezone.utc).isoformat(timespec="microseconds")
        mode = " foreground" if foreground else ""
        log_handle.write(f"\n===== {stamp} mcauto 启动{mode} =====\n".encode("utf-8"))
        log_handle.flush()        # 记下启动前已有的字节数：wait_ready 只认这之后新写的日志，
        # 否则上一次运行残留的 "Done (…)" 会立刻命中，假启动成功、接着 RCON 连不上。
        start_offset = log_handle.tell()

        kwargs: dict[str, Any] = {}
        if foreground:
            stdout_target = None  # 直接继承终端，方便 systemd / 手动看输出
        else:
            stdout_target = log_handle
            if os.name == "nt":
                kwargs["creationflags"] = (
                    subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS  # type: ignore[attr-defined]
                )
            else:
                kwargs["start_new_session"] = True

        try:
            proc = subprocess.Popen(
                argv,
                cwd=str(self.path),
                stdin=subprocess.PIPE if foreground else subprocess.DEVNULL,
                stdout=stdout_target,
                stderr=subprocess.STDOUT if foreground else stdout_target,
                env=env,
                **kwargs,
            )
        except OSError:
            log_handle.write(b"===== mcauto JVM launch failed =====\n")
            raise
        finally:
            log_handle.close()
        self.pid_path.write_text(str(proc.pid), encoding="utf-8")

        if watch and not foreground:
            # 面板点"启动"是**不等**的（HTTP 不能卡几十秒），所以失败原因只能
            # 在后台盯出来，写进 meta.last_crash 让前端轮询取。
            _spawn_watcher(self, proc, start_offset)

        if wait_ready and not foreground:
            self.wait_ready(timeout=ready_timeout, echo=echo, since=start_offset)
        return proc.pid

    def wait_ready(
        self, *, timeout: float = 300.0, echo: bool = True, since: int = 0
    ) -> bool:
        """盯日志等 ``Done (x.xxs)!``。超时不算失败，返回 False。

        ``since`` 是日志文件里"启动之前就存在"的字节数。一定要传：
        控制台日志是追加写入的，上一次运行留下的启动完成标记如果被扫到，
        就会误判成"已经起来了"，紧接着 RCON/status 全连不上（实测踩过）。
        """
        deadline = time.monotonic() + timeout
        seen = since
        while time.monotonic() < deadline:
            if not self.running:
                raise self.explain_failure(seen)
            seen, tail = self._read_console_since(seen)
            if tail:
                if echo:
                    for line in tail.splitlines()[-40:]:
                        print(f"    | {line}")
                if READY_RE.search(tail):
                    if self.meta.last_crash:
                        # 这次起来了，上次的失败记录就过期了
                        self.meta.last_crash = {}
                        self.save()
                    return True
            time.sleep(0.5)
        if echo:
            print(f"  [warn] 等了 {timeout:.0f}s 还没看到启动完成标记，可能仍在加载")
        return False

    def explain_failure(self, since: int = 0, *, save: bool = True) -> RuntimeError:
        """读本次启动的日志、认出失败原因、落到实例上，返回带诊断的异常。

        为什么在这里做而不是在 CLI/面板里：崩溃可能发生在三个入口——命令行、
        面板点启动、守护进程自己拉起（没人看屏幕）。诊断结果存进
        ``mcauto.json`` 的 ``last_crash``，之后谁来看都能复现这段结论；
        同时写一份 ``logs/mcauto-crash.txt``，方便直接发给别人。
        """
        if since:
            _, body = self._read_console_since(since)
        else:
            body = self._read_console()
        if not body.strip():
            body = "\n".join(self.tail(200))
        diag = crash.analyse(body, memory=self.meta.memory, phys_mb=_phys_mb())
        lines = body.splitlines()[-40:] if body else []
        self.meta.last_crash = {"at": _now(), "diagnosis": diag, "tail": lines}
        if save:
            self.save()
        text = crash.render(diag, tail=lines[-12:])

        # 记到实例自己的 logs 里：控制台日志会被轮转，这份不会
        try:
            note = self.path / "logs" / "mcauto-crash.txt"
            note.parent.mkdir(parents=True, exist_ok=True)
            note.write_text(f"===== {_now()} =====\n{text}\n", encoding="utf-8")
        except OSError:
            pass
        return RuntimeError(
            f"{self.meta.name} 启动过程中退出了。\n{text}\n（完整日志：{self.console_log}）"
        )

    def crash_check(self) -> dict[str, Any]:
        """不写盘地"现在就查一次"：面板上点「重新检测」走这里。"""
        body = self._read_console()
        diag = crash.analyse(body, memory=self.meta.memory, phys_mb=_phys_mb())
        return {
            "at": _now(),
            "diagnosis": diag,
            "tail": body.splitlines()[-40:] if body else [],
            "saved": self.meta.last_crash,
        }

    def apply_fix(self, kind: str) -> tuple[bool, str]:
        """按下诊断给的"一键修"。返回 (有没有改动, 给人看的一句话)。

        只做确定性的动作：改配置、换端口、装 Java。**不**自动删存档、不自动
        动 mod —— 那些一步错就是数据事故，得人来点。
        """
        if kind == "memory":
            old = self.meta.memory
            suggest = self.meta.memory
            diag = (self.meta.last_crash or {}).get("diagnosis") or {}
            if diag.get("suggest"):
                suggest = diag["suggest"]
            try:
                self.meta.memory = crash.normalize_memory(suggest)
            except crash.HeapError:
                self.meta.memory = "5G"
            self.save()
            return True, f"堆内存 {old} → {self.meta.memory}（单位写全了）"
        if kind == "eula":
            self.meta.eula_accepted = True
            self.prepare_files(accept_eula=True)
            self.save()
            return True, "已同意 EULA（eula.txt 写成 true，并记进 mcauto.json）"
        if kind == "port":
            old = self.meta.port
            port = _free_port(old)
            if port == old:
                return False, f"{old} 现在是空的，端口不是失败原因"
            self.meta.port = port
            self.meta.rcon_port = _free_port(port + 10)
            self.meta.rcon_password = self.meta.rcon_password or random_password()
            self.prepare_files()
            self.save()
            return True, f"端口 {old} → {port}（RCON 跟着换成 {self.meta.rcon_port}）"
        if kind == "jvm_default":
            from .loaders import DEFAULT_JVM_FLAGS

            launcher = dict(self.meta.launcher)
            before = len(launcher.get("jvm_flags") or [])
            launcher["jvm_flags"] = list(DEFAULT_JVM_FLAGS)
            self.meta.launcher = launcher
            self.save()
            return True, (
                f"JVM 参数 {before} 条 → 内置 Aikar 那套 {len(DEFAULT_JVM_FLAGS)} 条"
                "（自己加的优化参数需要重新加回来）"
            )
        if kind == "java":
            from . import java as java_mod

            want = java_mod.required_java(self.meta.minecraft)
            self.meta.java = ""
            exe = self.fix_java(log=lambda _m: None)
            self.save()
            return True, f"换成 Java {want}: {exe}"
        return False, f"不认识的修法 {kind!r}"

    def stop(self, *, timeout: float = 90.0, echo: bool = True, mark: bool = True) -> bool:
        """停服务器。

        `mark=True` 表示"这是用户要停"，会在开始时留下 `mcauto.stopped` 标记，
        托管守护进程看到它就不当成崩溃。内部重启（守护进程自己停-等-起）必须传
        `mark=False`：否则守护进程自己写的标记会把它自己后面的判断搞乱。
        """
        # 先立牌子，再动手。早先是等进程真死了才写标记，于是中间那 10~30 秒的优雅关服窗口里
        # 守护进程看到"不在运行 + 没标记" → 判定崩溃 → 排队重启，正好和用户的"停止"打架。
        if mark:
            self._mark_stopped()

        pid = self.pid()
        if pid is None:
            self.pid_path.unlink(missing_ok=True)
            return True
        # The next launch removes the stop file; preserve the stop request in the log.
        try:
            with self.console_log.open("ab") as handle:
                handle.write(b"\n===== mcauto JVM stop requested =====\n")
        except OSError:
            pass

        if echo:
            print(f"  正在停止 {self.meta.name} (pid {pid}) …")

        # 1) RCON（后台启动时没有 stdin，只能走这条）
        sent = False
        if self.meta.rcon_password:
            try:
                rcon.query("127.0.0.1", self.meta.rcon_port, self.meta.rcon_password, "stop", timeout=8)
                sent = True
            except Exception:  # noqa: BLE001
                sent = False

        # 2) 直接发信号：POSIX 的 SIGTERM 会被 JVM 当作关闭钩子
        if not sent and os.name != "nt":
            try:
                os.kill(pid, signal.SIGTERM)
                sent = True
            except OSError:
                sent = False
        elif not sent and os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(pid)],
                    capture_output=True,
                    timeout=20,
                )
                sent = True
            except (OSError, subprocess.SubprocessError):
                sent = False

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not pid_alive(pid):
                self.pid_path.unlink(missing_ok=True)
                self._mark_stopped()
                return True
            time.sleep(0.7)

        # 3) 兜底强杀
        if echo:
            print("  优雅关闭超时，强制结束进程")
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, timeout=20)
            else:
                os.kill(pid, signal.SIGKILL)
        except (OSError, subprocess.SubprocessError):
            pass
        time.sleep(1.0)
        self.pid_path.unlink(missing_ok=True)
        self._mark_stopped()
        return not pid_alive(pid)

    def _mark_stopped(self) -> None:
        """写"这是手动停止"的标记，让托管守护进程别把它当崩溃拉起来。"""
        try:
            self.stop_marker.write_text(_now() + "\n", encoding="utf-8")
        except OSError:
            pass

    def send(self, text: str) -> str:
        """执行一条控制台命令：优先 RCON，退回 stdin 不可用。"""
        if not self.running:
            raise RuntimeError(f"{self.meta.name} 没在运行")
        if self.meta.rcon_password:
            try:
                return rcon.query("127.0.0.1", self.meta.rcon_port, self.meta.rcon_password, text)
            except Exception:  # noqa: BLE001
                pass
        raise RuntimeError(
            "RCON 不可用（未启用或密码不对），后台进程无法注入 stdin 命令。"
            "请用 --foreground 启动，或在 server.properties 里开启 enable-rcon"
        )

    # -- 日志 ---------------------------------------------------------
    def _read_console(self) -> str:
        try:
            return self.console_log.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def _read_console_since(self, offset: int) -> tuple[int, str]:
        """从字节偏移 ``offset`` 读新增的日志，返回 (新偏移, 文本)。"""
        try:
            with self.console_log.open("rb") as fh:
                fh.seek(offset)
                data = fh.read()
        except OSError:
            return offset, ""
        return offset + len(data), data.decode("utf-8", "replace")

    def log_path(self) -> Path:
        return self.mc_log if self.mc_log.is_file() else self.console_log

    def tail(self, lines: int = 60) -> list[str]:
        path = self.log_path()
        if not path.is_file():
            return []
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return []
        return text.splitlines()[-lines:]

    def follow(self) -> Iterator[str]:
        path = self.log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        pos = 0
        try:
            if path.is_file():
                with path.open("rb") as f:
                    f.seek(0, os.SEEK_END)
                    pos = f.tell()
            while True:
                if path.is_file():
                    with path.open("rb") as f:
                        f.seek(pos)
                        chunk = f.read()
                        pos = f.tell()
                    if chunk:
                        for line in chunk.decode("utf-8", errors="replace").splitlines():
                            yield line
                else:
                    time.sleep(0.4)
                    continue
                time.sleep(0.3)
        except KeyboardInterrupt:
            return

    # -- 状态 ---------------------------------------------------------
    def status(self) -> dict[str, Any]:
        pid = self.pid()
        return {
            "name": self.meta.name,
            "running": pid is not None,
            "pid": pid,
            "loaders": f"{self.meta.loader} {self.meta.loader_version}".strip(),
            "minecraft": self.meta.minecraft,
            "pack": self.meta.pack_title or self.meta.pack_slug,
            "pack_version": self.meta.pack_version_number,
            "memory": self.meta.memory,
            "port": self.meta.port,
            "path": str(self.path),
        }


# ---------------------------------------------------------------- 集合操作


def list_instances(settings: Settings) -> list[Instance]:
    out: list[Instance] = []
    if not settings.servers_dir.is_dir():
        return out
    for child in sorted(settings.servers_dir.iterdir()):
        if not child.is_dir():
            continue
        try:
            out.append(Instance.load(child, settings))
        except (FileNotFoundError, ValueError, json.JSONDecodeError):
            continue
    return out


def _cmdline_of(pid: int) -> str:
    """读一个进程的命令行。读不到就返回空串（跨平台、不抛异常）。"""
    try:
        if os.name == "nt":
            out = subprocess.run(
                ["powershell.exe", "-NoProfile", "-Command",
                 f"(Get-CimInstance Win32_Process -Filter \"ProcessId={pid}\").CommandLine"],
                capture_output=True, timeout=10,
            ).stdout.decode("utf-8", "replace")
            return out.strip()
        return Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return ""


def _java_pids() -> list[int]:
    """这台机器上的 java 进程（不依赖 psutil）。"""
    pids: list[int] = []
    try:
        if os.name == "nt":
            out = subprocess.run(
                ["powershell.exe", "-NoProfile", "-Command",
                 "Get-Process -Name java -ErrorAction SilentlyContinue | ForEach-Object { $_.Id }"],
                capture_output=True, timeout=15,
            ).stdout.decode("utf-8", "replace")
            pids = [int(x) for x in out.split() if x.strip().isdigit()]
        else:
            for entry in Path("/proc").iterdir():
                if entry.name.isdigit() and (entry / "comm").exists():
                    try:
                        if (entry / "comm").read_text().strip() == "java":
                            pids.append(int(entry.name))
                    except OSError:
                        pass
    except Exception:  # noqa: BLE001
        return []
    return pids


def kill_orphans(settings: Settings, *, force: bool = True) -> list[int]:
    """杀掉仍然挂在某个实例目录下的 java 进程（"全部停止"用）。

    只认命令里出现的实例目录，别的一律不动 —— 用户机器上可能还跑着别的东西。
    """
    servers = str(settings.servers_dir).rstrip("/\\").lower()
    killed: list[int] = []
    for pid in _java_pids():
        line = _cmdline_of(pid).lower()
        if not line or servers not in line:
            continue
        try:
            if force and os.name == "nt":
                subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, timeout=10)
            elif force:
                os.kill(pid, 9)
            else:
                continue
            killed.append(pid)
        except Exception:  # noqa: BLE001
            continue
    return killed


def get_instance(settings: Settings, name: str) -> Instance:
    path = settings.server_dir(name)
    if not path.is_dir():
        raise FileNotFoundError(f"没有名为 {name} 的服务器（{path} 不存在）")
    return Instance.load(path, settings)
