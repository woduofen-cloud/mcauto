"""FastAPI 网页面板：把命令行里能做的事全搬到浏览器上。

设计取舍（为什么这么写）:

* **路由都是同步 ``def``**。FastAPI 会把同步端点丢进线程池，省得一个
  ``rcon.query`` 或 ``process_stats`` 阻塞事件循环；这里没有任何需要
  ``async`` 的真实异步 IO——所有下游都是阻塞的 subprocess/文件/rcopen。
* **任务用线程 + 内存日志表**，不用队列：一个整合包安装就是一个 ``threading.Thread``，
  往任务对象里追加日志，前端按 ``after`` 偏移增量取。进程重启任务就没了，
  这在面板场景够用（要持久化应该去看 ``logs/mcauto-console.log``）。
* **日志按字节偏移增量读**。整包服务端的日志能到几十 MB，每次全量读会让
  面板自己变成性能瓶颈；前端只问"我上次读到第 N 字节，之后有什么新的"。
* **CPU 采样有状态**（``stats.process_stats``），所以 ``/stats`` 端点被调用
  两次以上才有意义；第一次返回 null 是正常的，前端显示占位符。
"""

from __future__ import annotations

import os
import platform
import secrets
import shlex
import shutil
import socket
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

from . import config
from . import crash, gpu as gpu_mod, geekbench as gb_mod, host as host_mod, memory as memory_mod, modrinth, rcon, tunnel
from . import uninstall as uninstall_mod
from . import update as update_mod
from .webui import CSS, HTML
from .webui_js import JS
from .config import Settings, docs_mode, load_settings, save_settings
from .manager import random_password
from .installer import (
    install_from_pack,
    install_modpack,
    install_vanilla_server,
    update_instance,
)
from .java import list_java
from .manager import (
    Instance,
    get_instance,
    list_instances,
    pid_alive,
    read_properties,
    write_properties,
)
from .rcon import RconClient
from .stats import process_stats, system_cpu_percent, system_stats

__all__ = ["create_app", "serve"]


# ---------------------------------------------------------------- 任务表


class Tasks:
    """后台任务（安装/更新）的进度表。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[str, dict[str, Any]] = {}

    def create(self, kind: str, label: str) -> dict[str, Any]:
        task = {
            "id": uuid.uuid4().hex[:12],
            "kind": kind,
            "label": label,
            "state": "running",
            "started": time.time(),
            "finished": None,
            "lines": [],
            "tail": "",
            "error": None,
        }
        with self._lock:
            self._items[task["id"]] = task
            # 只留最近 40 个，长期开着的面板不会把内存耗光
            if len(self._items) > 40:
                for old in sorted(self._items.values(), key=lambda t: t["started"])[:-40]:
                    self._items.pop(old["id"], None)
        return task

    def log(self, task_id: str, message: str) -> None:
        with self._lock:
            task = self._items.get(task_id)
            if task is None:
                return
            task["lines"].append(str(message))
            if len(task["lines"]) > 4000:
                del task["lines"][:-2000]
            task["tail"] = "\n".join(task["lines"][-60:])

    def finish(self, task_id: str, error: str | None = None) -> None:
        with self._lock:
            task = self._items.get(task_id)
            if task is None:
                return
            task["state"] = "error" if error else "ok"
            task["finished"] = time.time()
            task["error"] = error
            if error:
                task["lines"].append(f"[错误] {error}")
            task["tail"] = "\n".join(task["lines"][-60:])

    def get(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            task = self._items.get(task_id)
            return None if task is None else dict(task)

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            items = sorted(self._items.values(), key=lambda t: t["started"], reverse=True)[:limit]
            return [{k: v for k, v in t.items() if k != "lines"} for t in items]


# ---------------------------------------------------------------- 小工具


def _fmt_uptime(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    seconds = int(seconds)
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, _ = divmod(rest, 60)
    if days:
        return f"{days}天{hours}小时"
    if hours:
        return f"{hours}小时{minutes}分"
    if minutes:
        return f"{minutes}分"
    return f"{seconds}秒"


def _parse_player_list(text: str) -> dict[str, Any]:
    """解析 RCON ``list`` 的返回。

    原版格式: ``There are 2 of a max of 20 players online: Steve, Alex``
    有的版本末尾没有冒号也没有名字，所以两头都要容错。
    """
    out: dict[str, Any] = {"online": None, "max": None, "names": []}
    if not text:
        return out
    head, _, tail = text.partition(":")
    words = head.replace(",", " ").split()
    for i, w in enumerate(words):
        if w.isdigit():
            if out["online"] is None:
                out["online"] = int(w)
            elif out["max"] is None:
                out["max"] = int(w)
    names = [n.strip() for n in tail.split(",") if n.strip()]
    out["names"] = names
    if out["online"] is None:
        out["online"] = len(names)
    return out


_TPS_CACHE: dict[str, tuple[float, float | None]] = {}
_TPS_TTL = 12.0


def _tps_of(inst: Instance, pool: "RconPool | None" = None) -> float | None:
    """尽力拿 TPS：Paper/Purpur 有 ``tps``，装了 spark 的有 ``spark tps``。

    原版和大多数 Fabric 整合包根本没有 TPS 概念，这里返回 None 而不是编一个
    假数字——面板显示"—"比显示一个错的好。

    结果缓存 12 秒：一次查询要打两轮 RCON（``tps`` 不认识再问 ``spark tps``），
    没装 spark 的包每次都要白跑两次往返，实测把 ``/stats`` 拖到 200 ms。
    TPS 是"最近一分钟的平均"，12 秒的旧值不影响读感。
    """
    import re

    key = str(inst.path)
    now = time.time()
    hit = _TPS_CACHE.get(key)
    if hit and now - hit[0] < _TPS_TTL:
        return hit[1]

    send = (lambda text: pool.command(inst, text)) if pool else (lambda text: inst.send(text))
    value: float | None = None
    for command in ("tps", "spark tps"):
        try:
            reply = send(command)
        except Exception:  # noqa: BLE001 - RCON 不可用/超时都走这里
            _TPS_CACHE[key] = (now, None)
            return None
        if not reply:
            continue
        lowered = reply.lower()
        if "unknown" in lowered or "incomplete" in lowered or "not found" in lowered:
            continue
        found = re.search(r"(\d+\.\d+|\d+)", reply)
        if found:
            candidate = float(found.group(1))
            if 0.0 <= candidate <= 100.0:
                value = candidate
                break
    _TPS_CACHE[key] = (now, value)
    return value


_STATS_CACHE: dict[int, tuple[float, "ProcessStats"]] = {}
_WATCHED: set[int] = set()
_STATS_INTERVAL = 2.0
_STATS_TTL = 4.0
_SAMPLER_LOCK = threading.Lock()
_SAMPLER_STARTED = False


def _sampler_loop() -> None:
    """每 2 秒给"被页面盯着的"服务端进程采一次样。

    CPU 百分比必须靠两次采样求差，早先的写法是在 ``/stats`` 里 ``sleep(0.15)``
    现采两次——页面一秒轮询一次，就等于每秒把一个请求挂住 150 ms（实测
    ``/stats`` 中位 179 ms）。改成后台线程后，请求只读缓存，直接掉到个位数。
    """
    while True:
        for pid in list(_WATCHED):
            stats = process_stats(pid)
            if stats is None:
                _WATCHED.discard(pid)
                _STATS_CACHE.pop(pid, None)
            else:
                _STATS_CACHE[pid] = (time.time(), stats)
        time.sleep(_STATS_INTERVAL)


def _cached_stats(pid: int) -> "ProcessStats | None":
    global _SAMPLER_STARTED
    with _SAMPLER_LOCK:
        if not _SAMPLER_STARTED:
            threading.Thread(target=_sampler_loop, name="mcauto-stats", daemon=True).start()
            _SAMPLER_STARTED = True
    _WATCHED.add(pid)
    hit = _STATS_CACHE.get(pid)
    if hit and time.time() - hit[0] <= _STATS_TTL:
        return hit[1]
    # 冷启动（进程刚被盯上）：现采两次，等 50 ms。只发生一次。
    stats = process_stats(pid)
    if stats is not None and stats.cpu_percent is None:
        time.sleep(0.05)
        stats = process_stats(pid) or stats
    if stats is not None:
        _STATS_CACHE[pid] = (time.time(), stats)
    return stats


class RconPool:
    """每个实例复用一条 RCON 连接。

    为什么不每次 ``inst.send()``（内部是 ``rcon.query``，连一次用完就关）：
    面板的指标轮询是每秒一次，每次都新建 TCP、重新认证，代价白花；
    更难看的是服务端每接一次连接就往日志里写两行
    ``[RCON Client /127.0.0.1 #42/INFO]: Thread RCON Client ... shutting down``，
    一分钟就能把玩家真正想看的日志刷没。

    所有命令串行化（RCON 本身就是一问一答，并发没有意义），
    连接坏了就丢掉重连一次。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._conns: dict[str, RconClient] = {}
        self._last_players: dict[str, tuple[float, dict[str, Any]]] = {}

    # -- 连接 ------------------------------------------------------
    def _connect(self, inst: Instance) -> RconClient:
        client = RconClient(
            host="127.0.0.1",
            port=inst.meta.rcon_port,
            password=inst.meta.rcon_password,
            timeout=8.0,
        )
        client.connect()
        return client

    def drop(self, name: str) -> None:
        with self._lock:
            client = self._conns.pop(name, None)
            self._last_players.pop(name, None)
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001 - 关不掉也无所谓
                pass

    def command(self, inst: Instance, text: str) -> str:
        name = inst.meta.name
        with self._lock:
            for attempt in range(2):
                client = self._conns.get(name)
                if client is None:
                    try:
                        client = self._connect(inst)
                    except Exception as exc:  # noqa: BLE001
                        raise RuntimeError(f"连不上 RCON：{exc}") from exc
                    self._conns[name] = client
                try:
                    return client.command(text)
                except Exception as exc:  # noqa: BLE001
                    # 服务端重启过、连接被对端关掉，都会走到这里：丢掉重来一次
                    try:
                        client.close()
                    except Exception:  # noqa: BLE001
                        pass
                    self._conns.pop(name, None)
                    if attempt == 1:
                        raise RuntimeError(f"RCON 命令失败：{exc}") from exc
            return ""

    # -- 玩家列表（带缓存） ----------------------------------------
    def players(self, inst: Instance, max_age: float = 2.0) -> dict[str, Any]:
        """``list`` 结果缓存 2 秒。

        页面 1 秒轮询一次，但玩家列表变化远没有那么快；
        缓存让每秒的命令量减半，也顺手挡掉了重复的 ``list``。
        """
        name = inst.meta.name
        now = time.monotonic()
        with self._lock:
            hit = self._last_players.get(name)
        if hit and now - hit[0] < max_age:
            return hit[1]
        data = _parse_player_list(self.command(inst, "list"))
        with self._lock:
            self._last_players[name] = (now, data)
        return data


def _instance_or_404(settings: Settings, name: str) -> Instance:
    try:
        return get_instance(settings, name)
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


def _mask_path(text: str, settings: Settings) -> str:
    """文档模式把数据目录换成 <数据目录>，别把用户名路径贴到 README 里。"""
    if not text or not docs_mode():
        return text
    return text.replace(str(settings.data_dir), "<数据目录>")


def _mask_status(data: dict[str, Any], settings: Settings) -> dict[str, Any]:
    if "path" in data:
        data["path"] = _mask_path(str(data.get("path") or ""), settings)
    return data


def _detail(inst: Instance) -> dict[str, Any]:
    data = inst.status()
    try:
        command = inst.command()
    except Exception:
        # 半装完、或者手动改坏的实例，启动参数可能是空的。这恰恰是"体检"要修的情况，
        # 不能因为拼不出命令行就把整个详情打成 500——那会把用户挡在门外，连修都点不到。
        command = ""
    data.update(
        {
            "java": inst.meta.java,
            "rcon_port": inst.meta.rcon_port,
            "created": inst.meta.created,
            "updated": inst.meta.updated,
            "launcher": inst.meta.launcher,
            "command": command,
            # 上次启动失败的原因（没有就是 {}）。顶栏和"控制台"页靠它显示红条，
            # 不用等用户点进某个页面才发现"上次是崩的"。
            "last_crash": inst.meta.last_crash or {},
        }
    )
    return data


# ---------------------------------------------------------------- 应用


def create_app(
    settings: Settings | None = None, supervisor: "Supervisor | None" = None
) -> FastAPI:
    settings = settings or load_settings()
    _start_update_probe(settings)
    token = os.environ.get("MCAUTO_TOKEN", "").strip()
    balloon_admin = os.environ.get("MCAUTO_BALLOON_ADMIN") == "1"
    tasks = Tasks()
    pool = RconPool()
    cpu_total = os.cpu_count() or 1
    # 托管守护进程由 serve() 起线程后传进来；测试里可以直接不传，
    # 那时 /api/host 会现场造一个"只读快照"用（不启动任何循环）
    host_ref: dict[str, Any] = {"sup": supervisor}

    def _send(inst: Instance, text: str, attempts: int = 3, delay: float = 0.4) -> str:
        """走连接池发一条 RCON 命令；刚启动那几秒连不上就短重试。"""
        last: Exception | None = None
        for attempt in range(attempts):
            try:
                return pool.command(inst, text)
            except RuntimeError as exc:
                last = exc
                if attempt + 1 < attempts:
                    time.sleep(delay)
        raise HTTPException(
            status_code=409,
            detail=f"RCON 没有响应：服务器可能还在启动，或者没开 enable-rcon。（{last}）",
        )

    app = FastAPI(title="mcauto", docs_url="/api/docs", openapi_url="/api/openapi.json")

    # -- 鉴权 ------------------------------------------------------
    @app.middleware("http")
    async def auth(request: Request, call_next):
        if not token:
            return await call_next(request)
        supplied = (
            request.headers.get("x-mcauto-token")
            or request.query_params.get("token")
            or request.cookies.get("mcauto_token")
            or ""
        )
        if not secrets.compare_digest(supplied, token):
            return PlainTextResponse("需要访问令牌：在 URL 后加 ?token=<MCAUTO_TOKEN>", status_code=401)
        response = await call_next(request)
        # 从 ?token= 进来的，发个 cookie，之后刷新页面就不用再带参数
        if request.query_params.get("token"):
            response.set_cookie(
                "mcauto_token", token, httponly=True, samesite="lax", max_age=30 * 86400
            )
        return response

    # -- 页面 ------------------------------------------------------
    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        """返回网页面板（H5 模式）。"""
        return (
            "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<title>mcauto 控制台</title>"
            f"<style>{CSS}</style></head><body>"
            f"{HTML}<script>{JS}</script></body></html>"
        )

    from .monitor import Monitor
    from .webui_js import MONITOR_HTML, MONITOR_JS

    monitor = Monitor(settings)

    @app.get("/monitor", response_class=HTMLResponse)
    def monitor_page() -> HTMLResponse:
        return HTMLResponse(
            '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>实例监控 · mcauto</title><style>{CSS}</style><body>'
            f'{MONITOR_HTML}<script>{MONITOR_JS}</script></body></html>',
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )

    def monitor_access(request: Request, *, change: bool = False) -> None:
        local = ("127.0.0.1", "::1", "localhost")
        if docs_mode() or (not token and (request.client is None or request.client.host not in local
                                          or request.url.hostname not in local)):
            raise HTTPException(403, "监控管理仅限本机或已启用访问令牌的面板")
        if change and request.headers.get("x-mcauto-monitor") != "1":
            raise HTTPException(403, "缺少监控管理请求标记")

    def monitor_call(call, *args):
        try:
            return call(*args)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        except OSError as exc:
            raise HTTPException(409, "无法访问本机监控文件或程序，请检查权限") from exc

    @app.get("/api/monitor")
    def monitor_status(request: Request) -> dict[str, Any]:
        monitor_access(request)
        data = monitor_call(monitor.status)
        data["alert_settings"] = monitor_call(monitor.alert_settings)
        return data

    @app.post("/api/monitor/config")
    def monitor_config(request: Request, body: dict[str, Any]) -> dict[str, Any]:
        monitor_access(request, change=True)
        return monitor_call(monitor.save, body)

    @app.post("/api/monitor/test")
    def monitor_test(request: Request, body: dict[str, Any]) -> dict[str, Any]:
        monitor_access(request, change=True)
        channel = body.get("channel")
        changes = body.get("config", {})
        if not isinstance(channel, str) or not isinstance(changes, dict):
            raise HTTPException(400, "请选择渠道并填写有效配置")
        return monitor_call(monitor.test, channel, changes)

    @app.post("/api/monitor/start")
    def monitor_start(request: Request) -> dict[str, Any]:
        monitor_access(request, change=True)
        monitor_call(monitor.start)
        return monitor_call(monitor.status)

    @app.post("/api/monitor/stop")
    def monitor_stop(request: Request) -> dict[str, Any]:
        monitor_access(request, change=True)
        monitor_call(monitor.stop)
        return monitor_call(monitor.status)


    @app.get("/api/health")
    def health() -> dict[str, Any]:
        from . import __version__

        return {"ok": True, "version": __version__}

    @app.get("/api/system")
    def api_system() -> dict[str, Any]:
        """整机指标。前端拿它画顶栏那三个小环和侧栏底部的系统条。

        ``cpu_percent`` 第一次采样是 None（要两次累计值求差），前端显示
        ``—`` 就行；宁可空着也不给一个假的 0%。
        """
        data = system_stats().as_dict()
        data["cpu_percent"] = system_cpu_percent()
        data["host"] = "demo-server" if docs_mode() else socket.gethostname()
        # 前端据此决定"静态模式下要不要跳过公网探测"：文档模式的 IP 是本地假值，探测不花钱
        data["docs"] = docs_mode()
        data["python"] = platform.python_version()
        # 前端要按平台给"堆内存能填多大"的建议：Windows 上驱动/内核态占用大，
        # Linux 上页缓存是可回收的，把物理内存几乎全给 JVM 是常规做法。
        data["platform"] = sys.platform
        data["is_windows"] = os.name == "nt"
        try:
            usage = shutil.disk_usage(settings.data_dir)
            data["disk"] = {
                "total": usage.total,
                "used": usage.used,
                "free": usage.free,
                "path": str(settings.data_dir),
            }
        except OSError:
            data["disk"] = None
        return data

    # -- 自己要不要升级 ------

    @app.post("/api/stop-all")
    def api_stop_all(body: dict | None = None) -> dict[str, Any]:
        """停止一切：挂起守护进程（不再自启/重启），停掉所有实例，清残留 java。

        ``{"force": true}`` 时对不听话的实例补一刀（TerminateProcess / taskkill）。
        """
        force = bool((body or {}).get("force"))
        return host_mod.stop_all(settings, force=force)

    @app.post("/api/resume")
    def api_resume() -> dict[str, Any]:
        """恢复守护进程（撤销"全部停止"）。"""
        host_mod.set_paused(settings, False)
        return {"ok": True, "paused": False}

    @app.get("/api/uninstall/plan")
    def api_uninstall_plan(purge_data: bool = False) -> dict[str, Any]:
        """卸载计划：要删哪些目录、多大。"""
        try:
            return uninstall_mod.plan(settings, purge_data=purge_data)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/uninstall")
    def api_uninstall(body: dict | None = None) -> dict[str, Any]:
        """生成并起一个分离的卸载脚本；调用方随后应退出。

        不在这里直接删：Windows 上正在被占用的目录删不掉，脚本要等本进程没了才能动手。
        """
        purge = bool((body or {}).get("purge_data"))
        try:
            script = uninstall_mod.launch(settings, purge_data=purge)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True, "script": str(script), "purge_data": purge}

    @app.get("/api/geekbench")
    def api_geekbench() -> dict[str, Any]:
        """LeGeekbench 可用性 + 历史成绩 + 是否在跑。"""
        return gb_mod.describe(settings)

    @app.post("/api/geekbench/run")
    def api_geekbench_run(version: str = "6", wait: bool = False) -> dict[str, Any]:
        """跑一轮 Geekbench。默认异步（一次要好几分钟），`wait=true` 就等着。"""
        if not wait:
            def worker() -> None:
                try:
                    gb_mod.run(settings, version)
                except Exception as exc:  # noqa: BLE001
                    print(f"[geekbench] 失败：{exc!r}")

            threading.Thread(target=worker, name="mcauto-geekbench", daemon=True).start()
            return {"ok": True, "started": version, "async": True}
        return {"ok": True, "result": gb_mod.run(settings, version)}

    @app.get("/api/instances/{name}/startup-audit")
    def api_startup_audit(name: str, tail: int = 400) -> dict[str, Any]:
        """扫最近一次启动的日志，把所有能认出来的毛病连同解决办法列出来。"""
        inst = _instance_or_404(settings, name)
        text = inst.tail(tail)
        return {"items": crash.audit("\n".join(text)), "lines": len(text)}

        # ---- 数据目录 / 气球（客户端用，网页版不铺 UI） ----
    @app.get("/api/datadir")
    def api_datadir() -> dict[str, Any]:
        s = settings
        return {"data_dir": str(s.data_dir), "pointer": str(config.pointer_path()),
                "servers": str(s.servers_dir), "exists": s.data_dir.is_dir()}


    @app.post("/api/datadir")
    def api_datadir_set(body: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        body = body or {}
        hop = str(body.get("path") or "").strip()
        if not hop:
            raise HTTPException(status_code=400, detail="要给一个路径，例如 D:\\mcauto")
        try:
            return config.set_data_dir(hop, move=bool(body.get("move")))
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=str(exc)) from exc


    @app.get("/api/memory/balloon")
    def api_balloon(request: Request) -> dict[str, Any]:
        plan = memory_mod.balloon_plan()
        if plan["driver"]["linux"] and not _balloon_local(request):
            plan["driver"].update(can_install=False, can_uninstall=False,
                                  reason="驱动操作需启用 MCAUTO_BALLOON_ADMIN=1 并从本机直连；也可登录服务器使用 CLI。")
        return plan


    @app.post("/api/memory/balloon")
    def api_balloon_apply(body: dict[str, Any] | None = None) -> dict[str, Any]:
        instance = (body or {}).get("instance")
        if instance is not None and (not isinstance(instance, str) or not instance.strip()):
            raise HTTPException(status_code=400, detail="实例名不能为空。")
        try:
            return memory_mod.apply_balloon(settings, instance)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    def _balloon_local(request: Request) -> bool:
        loopback = {"127.0.0.1", "::1"}
        origin = request.headers.get("origin")
        return (balloon_admin and request.client is not None and request.client.host in loopback
                and request.url.hostname in loopback | {"localhost"}
                and (origin is None or origin == f"{request.url.scheme}://{request.url.netloc}"))

    @app.post("/api/memory/balloon/driver")
    def api_balloon_driver(request: Request, body: dict[str, Any]) -> dict[str, Any]:
        if not _balloon_local(request) or request.headers.get("x-mcauto-balloon") != "1":
            raise HTTPException(status_code=403, detail="驱动操作需启用 MCAUTO_BALLOON_ADMIN=1 并从本机直连。")
        try:
            return memory_mod.change_balloon_driver(body.get("action"), confirmation=body.get("confirmation", ""))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc


    @app.post("/api/shutdown")
    def api_shutdown() -> dict[str, Any]:
        """关掉窗口时用：先把所有服务器停干净，再让面板自己退出。"""

        result = host_mod.stop_all(settings, timeout=20.0, log=lambda _m: None)
        import os
        import threading

        def _bye() -> None:
            import time

            time.sleep(0.8)
            os._exit(0)

        threading.Thread(target=_bye, name="mcauto-shutdown", daemon=True).start()
        return {"ok": True, "stopped": result.get("stopped", [])}

    @app.get("/api/gpu")
    def api_gpu() -> dict[str, Any]:
        """有没有 GPU 渲染能力（窗口模式靠它）。"""

        return gpu_mod.detect()


    @app.get("/api/update")
    def api_update() -> dict[str, Any]:
        """看一眼有没有新版本。带 6 小时缓存，不会每次都打 GitHub。"""
        info = update_mod.check(settings)
        info["auto_update"] = update_mod.auto_update_mode(settings)
        return info

    @app.post("/api/update/policy")
    def api_update_policy(body: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        """改自动更新策略：off 不查 / notify 只提示 / download 自动下载到 .mcauto-update。"""
        body = body or {}
        mode = str(body.get("mode") or "").strip().lower()
        if mode not in ("off", "notify", "download"):
            raise HTTPException(status_code=400, detail="只能是 off / notify / download")
        settings.auto_update = mode
        saved = config.save_settings(settings)
        return {"ok": True, "auto_update": mode, "saved": str(saved)}

    @app.post("/api/update/check")
    def api_update_check(force: bool = True) -> dict[str, Any]:
        """重查一次。默认**跳过缓存**——这个接口就是「重新检查」按钮点出来的。

        想读缓存请显式传 `?force=false`。
        """
        return update_mod.check(settings, force=force)

    @app.post("/api/update/apply")
    def api_update_apply() -> dict[str, Any]:
        """下载 + 解包 + 生成替换脚本。**不替换正在运行的目录。**

        真要换包得等用户关掉 mcauto 后跑 `apply-update.cmd`——Windows 上正在被
        占用的 exe 换不掉，硬换只会把一个好好的安装搞成两半。
        """
        info = update_mod.check(settings, force=True)
        if info.get("error"):
            raise HTTPException(status_code=400, detail=info["error"])
        if not info.get("newer"):
            raise HTTPException(status_code=400, detail="已经是最新版本了")
        try:
            return update_mod.apply(info, update_mod.pack_root_from_vendor())
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"下载失败：{exc}") from exc

    # -- 实例 ------------------------------------------------------
    @app.get("/api/instances")
    def api_instances() -> list[dict[str, Any]]:
        return [_mask_status(inst.status(), settings) for inst in list_instances(settings)]

    @app.get("/api/instances/{name}")
    def api_instance(name: str) -> dict[str, Any]:
        return _mask_status(_detail(_instance_or_404(settings, name)), settings)

    @app.post("/api/instances/{name}/start")
    def api_start(name: str) -> dict[str, Any]:
        inst = _instance_or_404(settings, name)
        # 上一次运行留下的 RCON 连接已经没用了，先丢掉再启动
        pool.drop(name)
        try:
            pid = inst.start(
                accept_eula=False, wait_ready=False, foreground=False, echo=False, watch=True
            )
        except crash.HeapError as exc:
            # 堆内存写坏了是配置错误，不是"起不来"，用 400 让人一眼知道改哪里
            raise HTTPException(
                status_code=400,
                detail=f"启动前就拦下了：{exc}　（改成 6G 或 6144 这种写法，见 设置 → 堆内存）",
            ) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True, "pid": pid}

    @app.post("/api/instances/{name}/stop")
    def api_stop(name: str) -> dict[str, Any]:
        inst = _instance_or_404(settings, name)
        ok = inst.stop(echo=False)
        pool.drop(name)
        return {"ok": ok}

    @app.post("/api/instances/{name}/restart")
    def api_restart(name: str) -> dict[str, Any]:
        inst = _instance_or_404(settings, name)
        inst.stop(echo=False)
        pool.drop(name)
        try:
            pid = inst.start(
                accept_eula=False, wait_ready=False, foreground=False, echo=False, watch=True
            )
        except crash.HeapError as exc:
            # 堆内存写坏了是配置错误，不是"起不来"，用 400 让人一眼知道改哪里
            raise HTTPException(
                status_code=400,
                detail=f"启动前就拦下了：{exc}　（改成 6G 或 6144 这种写法，见 设置 → 堆内存）",
            ) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True, "pid": pid}

    @app.delete("/api/instances/{name}")
    def api_remove(name: str, keep_files: int = 1) -> dict[str, Any]:
        import shutil

        inst = _instance_or_404(settings, name)
        if inst.running:
            raise HTTPException(status_code=409, detail="先停止服务器再删除")
        pool.drop(name)
        if keep_files:
            (inst.path / "mcauto.json").unlink(missing_ok=True)
            (inst.path / "mcauto.pid").unlink(missing_ok=True)
        else:
            shutil.rmtree(inst.path, ignore_errors=True)
        return {"ok": True}

    @app.get("/api/instances/{name}/stats")
    def api_stats(name: str) -> dict[str, Any]:
        inst = _instance_or_404(settings, name)
        pid = inst.pid()
        payload: dict[str, Any] = {
            "running": pid is not None,
            "pid": pid,
            "cpu_percent": None,
            "rss_mb": None,
            "threads": None,
            "uptime_s": None,
            "uptime_text": "—",
            "players": {"online": None, "max": None, "names": []},
            "tps": None,
        }
        if pid is None:
            return payload

        stats = _cached_stats(pid)
        if stats is not None:
            payload.update(stats.as_dict())
            payload["uptime_text"] = _fmt_uptime(stats.uptime_s)
            # psutil 口径是一个核 100%，任务管理器口径是整机 100%。
            # 用户看的是任务管理器，所以这里除以核数，同时把原始值留着。
            raw_cpu = payload.get("cpu_percent")
            if raw_cpu is not None:
                payload["cpu_percent_raw"] = raw_cpu
                payload["cpu_percent"] = round(raw_cpu / max(1, cpu_total), 1)

        if inst.meta.rcon_password:
            try:
                payload["players"] = pool.players(inst)
            except Exception:  # noqa: BLE001 - 服务器启动中拿不到就算了
                pass
            payload["tps"] = _tps_of(inst, pool)
            if payload["players"].get("max") is None:
                props = _properties_of(inst)
                try:
                    payload["players"]["max"] = int(props.get("max-players", 20))
                except (TypeError, ValueError):
                    pass
        return payload

    @app.get("/api/instances/{name}/logs")
    def api_logs(
        name: str, after: int = 0, limit: int = 800, tail: int = 0
    ) -> dict[str, Any]:
        # 参数名不能叫 max/min/len——一旦叫了这个名字，下面调用内置函数就会
        # 报 "int object is not callable"，而且只有真的走到那行才炸。
        inst = _instance_or_404(settings, name)
        if tail:
            lines = inst.tail(tail)
            return {"offset": 0, "text": "\n".join(lines), "lines": lines}

        path = inst.console_log
        try:
            size = path.stat().st_size
        except OSError:
            return {"offset": 0, "text": ""}
        start = max(0, min(after, size))
        # 一次最多回 512 KB：页面切走很久回来时，中间的东西没必要全要
        hard_cap = 512 * 1024
        if size - start > hard_cap:
            start = size - hard_cap
        try:
            with path.open("rb") as fh:
                fh.seek(start)
                data = fh.read()
        except OSError:
            return {"offset": start, "text": ""}
        text = data.decode("utf-8", "replace")
        lines = text.split("\n")
        if limit and len(lines) > limit:
            lines = lines[-limit:]
            text = "\n".join(lines)
        return {"offset": size, "text": text}

    @app.post("/api/instances/{name}/command")
    def api_command(name: str, body: dict[str, Any]) -> dict[str, Any]:
        inst = _instance_or_404(settings, name)
        text = str(body.get("text") or "").strip()
        if not text:
            raise HTTPException(status_code=400, detail="命令不能为空")
        return {"ok": True, "reply": _send(inst, text)}

    @app.get("/api/instances/{name}/players")
    def api_players(name: str) -> dict[str, Any]:
        inst = _instance_or_404(settings, name)
        if not inst.running:
            raise HTTPException(status_code=409, detail="服务器没在运行")
        return pool.players(inst, max_age=0.0)

    # -- 白名单 ----------------------------------------------------
    @app.get("/api/instances/{name}/whitelist")
    def api_whitelist(name: str) -> dict[str, Any]:
        inst = _instance_or_404(settings, name)
        if inst.running and inst.meta.rcon_password:
            try:
                reply = _send(inst, "whitelist list")
                head, _, tail = reply.partition(":")
                names = [n.strip() for n in tail.split(",") if n.strip()]
                return {"names": names, "source": "rcon"}
            except Exception:  # noqa: BLE001
                pass
        path = inst.path / "whitelist.json"
        if not path.is_file():
            return {"names": [], "source": "file", "note": "白名单是空的（还没有 whitelist.json）"}
        try:
            import json

            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"names": [], "source": "file", "note": "whitelist.json 读不了"}
        names = [str(e.get("name", "")) for e in raw if isinstance(e, dict)]
        return {"names": [n for n in names if n], "source": "file"}

    @app.post("/api/instances/{name}/whitelist")
    def api_whitelist_edit(name: str, body: dict[str, Any]) -> dict[str, Any]:
        inst = _instance_or_404(settings, name)
        op = str(body.get("op") or "add")
        player = str(body.get("name") or "").strip()
        if not player:
            raise HTTPException(status_code=400, detail="缺少玩家名")
        if not inst.running:
            raise HTTPException(
                status_code=409,
                detail="服务器没在运行。加白名单要服务器在线（它自己会算 UUID），先启动服务器。",
            )
        reply = _send(inst, f"whitelist {op} {player}")
        if op == "add":
            try:
                _send(inst, "whitelist reload")
            except Exception:  # noqa: BLE001
                pass
        return {"ok": True, "reply": reply}

    # -- 管理员（OP） ----------------------------------------------
    # 原版没有 "op list" 命令，所以名单读 ops.json，增删还是走 RCON
    # （让服务端自己维护 ops.json，我们不去写它）。
    @app.get("/api/instances/{name}/ops")
    def api_ops(name: str) -> dict[str, Any]:
        inst = _instance_or_404(settings, name)
        path = inst.path / "ops.json"
        if not path.is_file():
            return {"names": [], "levels": {}, "note": "还没有 ops.json（没设过管理员）"}
        try:
            import json

            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"names": [], "levels": {}, "note": "ops.json 读不了"}
        names: list[str] = []
        levels: dict[str, int] = {}
        for entry in raw if isinstance(raw, list) else []:
            if not isinstance(entry, dict):
                continue
            who = str(entry.get("name") or "").strip()
            if not who:
                continue
            names.append(who)
            levels[who] = int(entry.get("level") or 4)
        return {"names": names, "levels": levels}

    @app.post("/api/instances/{name}/ops")
    def api_ops_edit(name: str, body: dict[str, Any]) -> dict[str, Any]:
        inst = _instance_or_404(settings, name)
        op = str(body.get("op") or "add")
        if op not in ("add", "remove"):
            raise HTTPException(status_code=400, detail="op 只能是 add 或 remove")
        player = str(body.get("name") or "").strip()
        if not player:
            raise HTTPException(status_code=400, detail="缺少玩家名")
        if not inst.running:
            raise HTTPException(status_code=409, detail="服务器没在运行，加管理员需要服务器在线")
        reply = _send(inst, f"{'op' if op == 'add' else 'deop'} {player}")
        return {"ok": True, "reply": reply}

    # -- 公网（云服务器 / 自己电脑 / 穿透） --------------------------
    @app.get("/api/tunnel/detect")
    def api_tunnel_detect(public: int = 1):
        info = tunnel.detect(probe_public=bool(public))
        mode = settings.share_mode if settings.share_mode in ("cloud", "desktop") else info["mode"]
        info["effective_mode"] = mode
        info["share_mode"] = settings.share_mode
        info["note"] = tunnel.require_online_note(mode)
        info["providers"] = [p.as_dict() for p in tunnel.PROVIDERS.values()]
        return info

    @app.put("/api/tunnel/mode")
    def api_tunnel_mode(body: dict[str, Any]):
        """人手覆盖检测结果：auto 让 mcauto 猜，cloud/desktop 是"我知道自己在哪"。"""
        wanted = str(body.get("mode") or "auto")
        if wanted not in ("auto", "cloud", "desktop"):
            raise HTTPException(status_code=400, detail="mode 只能是 auto / cloud / desktop")
        settings.share_mode = wanted
        save_settings(settings)
        return {"ok": True, "mode": wanted}

    @app.get("/api/instances/{name}/tunnel")
    def api_tunnel_status(name: str):
        inst = _instance_or_404(settings, name)
        st = tunnel.status(inst)
        st["host"] = tunnel.detect(probe_public=False)
        st["providers"] = [p.as_dict() for p in tunnel.PROVIDERS.values()]
        st["saved"] = inst.meta.tunnel or {}
        return st

    @app.post("/api/instances/{name}/tunnel")
    def api_tunnel_save(name: str, body: dict[str, Any]):
        """只存配置（token 之类），不起进程——想立刻生效再单独调 start。"""
        inst = _instance_or_404(settings, name)
        provider = str(body.get("provider") or "")
        if provider not in tunnel.PROVIDERS:
            raise HTTPException(status_code=400, detail="未知的穿透方案")
        cfg = body.get("cfg") or {}
        if not isinstance(cfg, dict):
            raise HTTPException(status_code=400, detail="cfg 必须是对象")
        inst.meta.tunnel = {"provider": provider, "cfg": {str(k): str(v) for k, v in cfg.items()}}
        inst.save()
        return {"ok": True, "provider": provider}

    @app.post("/api/instances/{name}/tunnel/start")
    def api_tunnel_start(name: str, body: dict[str, Any]):
        inst = _instance_or_404(settings, name)
        provider = str(body.get("provider") or "")
        meta = tunnel.PROVIDERS.get(provider)
        if not meta:
            raise HTTPException(status_code=400, detail="未知的穿透方案")
        if not meta.auto:
            raise HTTPException(status_code=400, detail=f"{meta.name} 需要手工配置，看下面的说明")
        if not inst.running:
            raise HTTPException(status_code=409, detail="先把服务器跑起来——穿透是转发端口，端点不通就没有意义")
        cfg = body.get("cfg") or (inst.meta.tunnel or {}).get("cfg") or {}
        missing = [f["label"] for f in meta.fields if not str(cfg.get(f["key"]) or "").strip() and f["key"] != "remote_port"]
        if missing:
            raise HTTPException(status_code=400, detail=f"还缺：{'、'.join(missing)}")
        try:
            inst.meta.tunnel = {"provider": provider, "cfg": {str(k): str(v) for k, v in cfg.items()}}
            inst.save()
            # wait=0：立刻返回，地址由前端轮询 /tunnel 拿（客户端握手要几秒，别卡住请求）
            return tunnel.start(inst, provider, {str(k): str(v) for k, v in cfg.items()}, settings, wait=0.0)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"穿透客户端启动失败：{exc}") from exc

    @app.post("/api/instances/{name}/tunnel/stop")
    def api_tunnel_stop(name: str):
        inst = _instance_or_404(settings, name)
        return tunnel.stop(inst)

    @app.get("/api/tunnel/frps")
    def api_tunnel_frps(port: int = 7000, token: str = ""):
        """给"自己有台云服务器"的人：这段丢进 frps.toml 就能当中转端。"""
        return {"text": tunnel.frps_config(port, token), "port": port}

    # -- 内存 --------------------------------------------------------

    @app.get("/api/instances/{name}/memory")
    def api_memory(name: str):
        """实时内存：JVM 堆账本 + 元空间 + RSS + 离堆差值 + 建议。"""
        from . import memory as memory_mod

        inst = _instance_or_404(settings, name)
        data = memory_mod.live(inst)
        return {
            "live": data,
            "advice": memory_mod.advice(inst, live_data=data),
            # 气球的可观测状态（VPS 上才有值）：驱动、sysfs 参数、看得到的 inflate/deflate
            "balloon": memory_mod.balloon_state(),
        }

    @app.get("/api/memory/virt")
    def api_memory_virt():
        """这台机器是不是虚拟机、有没有气球驱动（机器级，不依赖实例）。"""
        from . import memory as memory_mod

        return memory_mod.virt_info().as_dict()

    @app.post("/api/instances/{name}/memory/gc")
    def api_memory_gc(name: str):
        """手动 Full GC 一次。会暂停服务端一小会儿，所以只由按钮触发。"""
        from . import memory as memory_mod

        inst = _instance_or_404(settings, name)
        try:
            return memory_mod.gc(inst)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.put("/api/instances/{name}/memory/mode")
    def api_memory_mode(name: str, body: dict[str, Any]):
        """切换 pinned / elastic。改的是启动参数，下次启动生效。"""
        from . import memory as memory_mod

        inst = _instance_or_404(settings, name)
        mode = str(body.get("mode") or "").strip().lower()
        try:
            changes = memory_mod.apply(inst, mode, log=lambda *_: None)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "mode": mode, "changes": changes, "restart_required": True}

    # -- 启动失败诊断 ------------------------------------------------

    @app.get("/api/instances/{name}/crash")
    def api_crash(name: str, fresh: int = 1):
        """上次启动失败的原因。``fresh=1`` 会拿当前日志重新判一次（默认）。

        返回 ``saved`` = 启动那一刻存下的结论，``diagnosis`` = 现在判的结论。
        两个都可能有：用户修好了一半（比如改了端口），重新判就不再是那个原因。
        """
        inst = _instance_or_404(settings, name)
        if not fresh:
            return {"saved": inst.meta.last_crash or {}, "diagnosis": None}
        return inst.crash_check()

    @app.post("/api/instances/{name}/crash/fix")
    def api_crash_fix(name: str, body: dict | None = None):
        """按下诊断给的"一键修"：memory / eula / port / java。"""
        inst = _instance_or_404(settings, name)
        kind = str((body or {}).get("kind") or "").strip()
        if not kind:
            raise HTTPException(status_code=400, detail="要说清修哪一项（kind）")
        if inst.running and kind in ("memory", "port", "java", "eula"):
            raise HTTPException(
                status_code=409,
                detail="服务器正在跑，改这些要重启才生效。先停止再修，或修完手动重启。",
            )
        try:
            changed, message = inst.apply_fix(kind)
        except (RuntimeError, OSError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "changed": changed, "message": message,
                "crash": inst.crash_check()}

    # -- 体检 --------------------------------------------------------

    @app.get("/api/instances/{name}/diagnose")
    def api_diagnose(name: str, public: bool = True):
        """跑一遍开服体检。`public=0` 跳过公网 IP 探测（快，但少一条结论）。"""
        from . import diagnose as diagnose_mod

        inst = _instance_or_404(settings, name)
        return diagnose_mod.run(inst, settings, probe_public=public).summary()

    @app.post("/api/instances/{name}/diagnose/fix")
    def api_diagnose_fix(name: str, body: dict | None = None):
        """修指定的 id；不给 ids 就把所有能自动修的修一遍。"""
        from . import diagnose as diagnose_mod

        inst = _instance_or_404(settings, name)
        report = diagnose_mod.run(inst, settings).summary()
        ids = (body or {}).get("ids") or [i["id"] for i in report["items"] if i.get("auto")]
        if inst.running and any(i in ids for i in ("heap", "jvm", "eula", "memory_elastic")):
            raise HTTPException(
                status_code=409,
                detail="这些项要重启服务器才生效。先停止服务器再修，或者修完手动重启。",
            )
        done = diagnose_mod.fix(inst, settings, list(ids))
        return {"ok": True, "done": done, "report": diagnose_mod.run(inst, settings).summary()}

    # -- 跑分 --------------------------------------------------------

    @app.get("/api/instances/{name}/bench")
    def api_bench_get(name: str):
        """最近一次跑分 + 历史。跑分很慢（几分钟），所以查询和触发分开。"""
        from . import bench as bench_mod

        inst = _instance_or_404(settings, name)
        runs = bench_mod.history(inst)
        return {
            "supported": bench_mod._supported(inst),
            "last": runs[0] if runs else None,
            "history": runs[:10],
            "reference": bench_mod.REFERENCE,
            "entities": bench_mod.ENTITY_COUNT,
            "current_version": bench_mod.BENCH_VERSION,
        }

    @app.post("/api/instances/{name}/bench")
    def api_bench_run(name: str, body: dict | None = None):
        """跑一次跑分。返回 task_id，前端拿它轮询进度（要几分钟）。"""
        from . import bench as bench_mod

        inst = _instance_or_404(settings, name)
        payload = body or {}
        keep = bool(payload.get("keep"))
        restart = payload.get("restart")
        task = tasks.create("bench", f"跑分 {name}")
        task_id = task["id"]

        def body_run(tid: str) -> None:
            bench_mod.run(
                inst,
                settings,
                keep=keep,
                restart_after=(None if restart is None else bool(restart)),
                log=lambda line: tasks.log(tid, line),
            )

        threading.Thread(target=_run_task, args=(task_id, body_run),
                         name=f"mcauto-bench-{name}", daemon=True).start()
        return {"task_id": task_id}

    # -- 模组与工具 -------------------------------------------------
    @app.get("/api/instances/{name}/mods")
    def api_mods(name: str, refresh: int = 0) -> dict[str, Any]:
        from . import mods as mods_mod

        inst = _instance_or_404(settings, name)
        return mods_mod.scan(inst, settings, refresh=bool(refresh))

    @app.post("/api/instances/{name}/mods/toggle")
    def api_mods_toggle(name: str, body: dict[str, Any]) -> dict[str, Any]:
        from . import mods as mods_mod

        inst = _instance_or_404(settings, name)
        filename = str(body.get("file") or "").strip()
        if not filename:
            raise HTTPException(status_code=400, detail="缺少文件名")
        try:
            return {"ok": True, **mods_mod.toggle(inst, filename)}
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/instances/{name}/pack")
    def api_pack(name: str, refresh: int = 0) -> dict[str, Any]:
        from . import mods as mods_mod

        inst = _instance_or_404(settings, name)
        return mods_mod.pack_info(inst, settings, refresh=bool(refresh))

    @app.get("/api/instances/{name}/tools")
    def api_tools(name: str) -> dict[str, Any]:
        from . import tools as tools_mod

        inst = _instance_or_404(settings, name)
        return tools_mod.overview(inst, settings)

    @app.get("/api/instances/{name}/logs/search")
    def api_logs_search(name: str, q: str = "", file: str = "", limit: int = 200) -> dict[str, Any]:
        from . import tools as tools_mod

        inst = _instance_or_404(settings, name)
        return tools_mod.search_logs(inst, q, limit=max(1, min(limit, 500)), file=file)

    # -- 托管（自动重启 / 定时重启 / 备份 / 看门狗）------------------
    def _supervisor() -> "Supervisor":
        """拿到守护进程实例；没起循环时现场造一个只读快照。"""
        sup = host_ref.get("sup")
        if sup is None:
            from .host import Supervisor

            sup = Supervisor(settings, echo=False)
            sup._refresh()  # noqa: SLF001 — 快照模式下只读一次
            host_ref["sup"] = sup
        return sup

    @app.get("/api/host")
    def api_host() -> dict[str, Any]:
        return _supervisor().status()

    @app.post("/api/host/backup")
    def api_host_backup() -> dict[str, Any]:
        made = _supervisor().backup_all()
        return {"ok": True, "files": made}

    @app.get("/api/instances/{name}/policy")
    def api_policy(name: str) -> dict[str, Any]:
        from . import policy as policy_mod

        inst = _instance_or_404(settings, name)
        pol = policy_mod.Policy.from_dict(inst.meta.policy)
        return {
            "policy": pol.to_dict(),
            "describe": pol.describe(),
            "default_globs": list(policy_mod.DEFAULT_BACKUP_GLOBS),
        }

    @app.put("/api/instances/{name}/policy")
    def api_policy_save(name: str, body: dict[str, Any]) -> dict[str, Any]:
        from . import policy as policy_mod

        inst = _instance_or_404(settings, name)
        incoming = body.get("policy") or body
        if not isinstance(incoming, dict):
            raise HTTPException(status_code=400, detail="policy 要是对象")
        merged = dict(inst.meta.policy)
        merged.update(incoming)
        pol = policy_mod.Policy.from_dict(merged)
        inst.meta.policy = pol.to_dict()
        inst.save()
        return {"ok": True, "policy": pol.to_dict(), "describe": pol.describe()}

    @app.get("/api/instances/{name}/backups")
    def api_backups(name: str) -> dict[str, Any]:
        from . import backup as backup_mod

        inst = _instance_or_404(settings, name)
        rows = backup_mod.list_backups(inst.path)
        try:
            total = sum(int(r["size"]) for r in rows)
        except (TypeError, ValueError):
            total = 0
        return {"backups": rows, "count": len(rows), "bytes": total, "dir": str(inst.backup_dir)}

    @app.post("/api/instances/{name}/backups")
    def api_backup_now(name: str) -> dict[str, Any]:
        """立即备份。可能压几十秒到几分钟，所以丢线程池，返回任务 id。"""
        from . import backup as backup_mod, policy as policy_mod

        inst = _instance_or_404(settings, name)
        pol = policy_mod.Policy.from_dict(inst.meta.policy)
        # 注意 tasks.create() 返回的是任务字典，不是 id
        task = tasks.create("backup", f"备份 {name}")
        task_id = task["id"]

        def body(tid: str) -> None:
            log = lambda msg: tasks.log(tid, str(msg))  # noqa: E731
            made = backup_mod.create(inst, policy=pol, log=log, reason="手动备份")
            if made is None:
                raise RuntimeError("没有可备份的内容")

        _spawn_existing(task_id, body)
        return {"task_id": task_id}

    @app.post("/api/instances/{name}/backups/restore")
    def api_backup_restore(name: str, body: dict[str, Any]) -> dict[str, Any]:
        from . import backup as backup_mod

        inst = _instance_or_404(settings, name)
        file = str(body.get("file") or "").strip()
        if not file:
            raise HTTPException(status_code=400, detail="缺少 file")
        if inst.running:
            raise HTTPException(status_code=409, detail="服务器还在运行，先停止再还原")
        try:
            backup_mod.restore(inst, file)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"ok": True, "file": file}

    @app.delete("/api/instances/{name}/backups/{file}")
    def api_backup_delete(name: str, file: str) -> dict[str, Any]:
        inst = _instance_or_404(settings, name)
        target = inst.backup_dir / Path(file).name
        if not target.is_file():
            raise HTTPException(status_code=404, detail=f"没有这份备份：{target.name}")
        target.unlink()
        return {"ok": True}

    # -- server.properties ----------------------------------------
    def _properties_of(inst: Instance) -> dict[str, str]:
        path = inst.path / "server.properties"
        return read_properties(path) if path.is_file() else {}

    @app.get("/api/instances/{name}/properties")
    def api_props(name: str) -> dict[str, Any]:
        inst = _instance_or_404(settings, name)
        return {"properties": _properties_of(inst), "running": inst.running}

    @app.put("/api/instances/{name}/properties")
    def api_props_save(name: str, body: dict[str, Any]) -> dict[str, Any]:
        inst = _instance_or_404(settings, name)
        updates = body.get("updates") or {}
        if not isinstance(updates, dict) or not updates:
            raise HTTPException(status_code=400, detail="没有要保存的项")
        path = inst.path / "server.properties"
        merged = write_properties(path, {str(k): str(v) for k, v in updates.items()})
        return {"ok": True, "properties": merged, "restart_required": inst.running}

    # -- 实例级设置（内存/端口/JVM 参数）--------------------------
    @app.post("/api/instances/{name}/config")
    def api_config(name: str, body: dict[str, Any]) -> dict[str, Any]:
        inst = _instance_or_404(settings, name)
        changed: list[str] = []

        memory = str(body.get("memory") or "").strip()
        if memory and memory != inst.meta.memory:
            # 这里一定要规范化：JVM 把裸数字当**字节**，用户写 5120 以为 5G，
            # 实际是 5 KB，启动时只报一行 "Too small maximum heap"（真实踩过）。
            from . import crash as crash_mod

            try:
                memory = crash_mod.normalize_memory(memory)
            except crash_mod.HeapError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            inst.meta.memory = memory
            changed.append("memory")

        port = body.get("port")
        if port is not None:
            try:
                new_port = int(port)
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="端口必须是数字") from None
            if not (1 <= new_port <= 65535):
                raise HTTPException(status_code=400, detail="端口超出范围")
            if new_port != inst.meta.port:
                inst.meta.port = new_port
                inst.meta.rcon_port = new_port + 10 if new_port + 10 < 65535 else 25575
                changed.append("port")
                # 端口变了要同步进 server.properties，否则 RCON 还指着老端口
                props = inst.path / "server.properties"
                if props.is_file():
                    write_properties(
                        props,
                        {"server-port": new_port, "rcon.port": inst.meta.rcon_port},
                    )

        flags_text = body.get("jvm_flags")
        if flags_text is not None:
            try:
                flags = shlex.split(str(flags_text))
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=f"JVM 参数解析失败: {exc}") from exc
            from .loaders import DEFAULT_JVM_FLAGS

            launcher = dict(inst.meta.launcher)
            launcher["jvm_flags"] = flags or list(DEFAULT_JVM_FLAGS)
            inst.meta.launcher = launcher
            changed.append("jvm_flags")

        if changed:
            inst.save()
        # memory 回给前端：写 5120 会被规范成 5120M，输入框要跟着变，不能装作没发生
        return {"ok": True, "changed": changed, "memory": inst.meta.memory}

    # -- Java ------------------------------------------------------
    @app.get("/api/java")
    def api_java() -> dict[str, Any]:
        found = [{"path": str(p), "major": m} for p, m in list_java(settings)]
        return {"javas": found}

    @app.get("/api/config")
    def api_config_show() -> dict[str, Any]:
        from dataclasses import asdict

        from . import __version__

        data = asdict(settings)
        data["config_path"] = str(settings.config_path)
        data["version"] = __version__
        return data

    # -- 发现 / 安装 -----------------------------------------------
    @app.get("/api/search")
    def api_search(
        q: str = "",
        limit: int = 20,
        loader: str = "",
        mc: str = "",
        server_only: int = 1,
        sort: str = "relevance",
        offset: int = 0,
    ) -> dict[str, Any]:
        total, packs = modrinth.search(
            q,
            loaders=[loader] if loader else None,
            game_versions=[mc] if mc else None,
            server_side="required" if server_only else None,
            limit=limit,
            offset=offset,
            index=sort,
        )
        return {
            "total": total,
            "packs": [
                {
                    "slug": p.slug,
                    "id": p.id,
                    "title": p.title,
                    "description": p.description,
                    "downloads": p.downloads,
                    "follows": p.follows,
                    "loaders": p.loaders,
                    "server_side": p.server_side,
                    "server_ok": p.server_ok,
                    "icon_url": p.icon_url,
                }
                for p in packs
            ],
        }

    @app.get("/api/projects/{slug}")
    def api_project(slug: str) -> dict[str, Any]:
        try:
            pack = modrinth.project(slug)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=404, detail=f"查不到这个整合包: {exc}") from exc
        try:
            vers = modrinth.versions(slug)
        except Exception:  # noqa: BLE001
            vers = []
        return {
            "slug": pack.slug,
            "id": pack.id,
            "title": pack.title,
            "description": pack.description,
            "server_ok": pack.server_ok,
            "server_side": pack.server_side,
            "loaders": pack.loaders,
            "versions": [
                {
                    "id": v.id,
                    "version_number": v.version_number,
                    "version_type": v.version_type,
                    "game_versions": v.game_versions,
                    "loaders": v.loaders,
                    "date": v.date_published,
                }
                for v in vers
            ],
        }

    def _run_task(task_id: str, body: Callable[[str], None]) -> None:
        """在后台线程里跑一个已经建好的任务。"""
        def run() -> None:
            try:
                body(task_id)
            except Exception as exc:  # noqa: BLE001 - 任务失败要原样呈现给前端
                tasks.finish(task_id, str(exc))
            else:
                tasks.finish(task_id)

        threading.Thread(target=run, name=f"mcauto-task-{task_id}", daemon=True).start()

    def _spawn(kind: str, label: str, body: Callable[[str], None]) -> dict[str, Any]:
        task = tasks.create(kind, label)
        _run_task(task["id"], body)
        return {"task_id": task["id"]}

    def _spawn_existing(task_id: str, body: Callable[[str], None]) -> None:
        _run_task(task_id, body)

    # ------------------------------------------------ 上传服务包 / 客户端转服务端

    def _uploads() -> Path:
        d = settings.data_dir / "uploads"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _free_server_port(want: int | None = None) -> tuple[int, int]:
        """给新实例挑一对端口：服务端 + RCON。

        先看传进来的；被占（或者和已有实例撞）就沿 25565 往上找，间隔 10 留着给 RCON。
        """
        used: set[int] = set()
        for inst in list_instances(settings):
            used.add(int(inst.meta.port))
            used.add(int(inst.meta.rcon_port))
        start = int(want) if want else int(settings.server_port or 25565)
        for offset in range(0, 400):
            port = start + offset
            if port > 65535:
                break
            if port in used:
                continue
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    sock.bind(("0.0.0.0", port))
                except OSError:
                    continue
            rcon = port + 10 if port + 10 < 65535 else port - 10
            if rcon in used:
                continue
            return port, rcon
        raise HTTPException(status_code=409, detail="没有空闲端口了")

    @app.post("/api/ports/free")
    def api_ports_free(body: dict[str, Any] | None = None) -> dict[str, Any]:
        want = (body or {}).get("port")
        port, rcon = _free_server_port(int(want) if want else None)
        return {"port": port, "rcon_port": rcon}

    @app.post("/api/upload/{uid}")
    async def api_upload(uid: str, request: Request) -> dict[str, Any]:
        """原始字节流直传：不分片、不用 multipart（离线包里没有 python-multipart）。"""
        if not uid.replace("-", "").isalnum():
            raise HTTPException(status_code=400, detail="upload id 不合法")
        suffix = ".zip"
        # 文件名可能是中文：浏览器只允许 header 里放 ISO-8859-1，所以前端用 encodeURIComponent
        # 编过再发，这里解回来。纯 ASCII 名字 unquote 之后不变。
        from urllib.parse import unquote

        raw_name = unquote(request.headers.get("x-filename") or "pack.zip")
        for cand in (".mrpack", ".zip"):
            if raw_name.lower().endswith(cand):
                suffix = cand
                break
        dest = _uploads() / (uid + suffix)
        (dest.with_suffix(".name")).write_text(raw_name, encoding="utf-8")
        size = 0
        with dest.open("wb") as fh:
            async for chunk in request.stream():
                if chunk:
                    fh.write(chunk)
                    size += len(chunk)
        if size == 0:
            dest.unlink(missing_ok=True)
            raise HTTPException(status_code=400, detail="上传是空的")
        return {"ok": True, "upload": uid, "name": raw_name, "bytes": size, "file": dest.name}

    def _upload_path(uid: str) -> Path:
        if not uid.replace("-", "").isalnum():
            raise HTTPException(status_code=400, detail="upload id 不合法")
        for suffix in (".mrpack", ".zip"):
            cand = _uploads() / (uid + suffix)
            if cand.is_file():
                return cand
        raise HTTPException(status_code=404, detail="这个上传包已经不在了")

    @app.post("/api/pack/inspect")
    def api_pack_inspect(body: dict[str, Any]) -> dict[str, Any]:
        uid = str(body.get("upload") or "").strip()
        if not uid:
            raise HTTPException(status_code=400, detail="缺少 upload")
        from . import convert as convert_mod

        archive = _upload_path(uid)
        work = _uploads() / (uid + "-peek")
        if work.exists():
            shutil.rmtree(work, ignore_errors=True)
        root = convert_mod.extract(archive, work)
        plan = convert_mod.inspect(root)
        data = plan.as_dict()
        data["upload"] = uid
        data["file"] = archive.name
        data["bytes"] = archive.stat().st_size
        data["ports"] = dict(zip(("port", "rcon_port"), _free_server_port(None)))
        return data

    @app.post("/api/pack/convert-path")
    def api_pack_convert_path(body: dict[str, Any]) -> dict[str, Any]:
        """按**本机路径**转换：客户端（Rune）用系统文件框选好包之后走这条。

        面板本来就跑在同一台机器上，所以本地路径比"客户端自己上传一遍"更省事。
        """
        raw = str(body.get("path") or "").strip().strip('"')
        if not raw:
            raise HTTPException(status_code=400, detail="缺少 path")
        archive = Path(raw).expanduser()
        if not archive.is_file():
            raise HTTPException(status_code=400, detail=f"找不到文件：{archive}")
        if archive.suffix.lower() not in {".zip", ".mrpack"}:
            raise HTTPException(status_code=400, detail="只支持 .zip / .mrpack")

        name = str(body.get("name") or archive.stem)
        memory = str(body.get("memory") or settings.memory)
        port, rcon = _free_server_port(int(body["port"]) if body.get("port") else None)
        convert = bool(body.get("convert", True))
        with_worlds = bool(body.get("with_worlds", False))
        mc = str(body.get("mc") or "").strip() or None
        loader = str(body.get("loader") or "").strip() or None
        label = ("转换客户端包 " if convert else "安装服务包 ") + name

        def body_fn(task_id: str) -> None:
            instance, report = install_from_pack(
                settings,
                archive,
                name=name,
                memory=memory,
                port=port,
                with_worlds=with_worlds,
                convert=convert,
                minecraft=mc,
                loader=loader,
                accept_eula=True,
                log=lambda m: tasks.log(task_id, m),
            )
            instance.meta.rcon_port = rcon
            instance.meta.rcon_password = random_password()
            instance.save()
            tasks.log(task_id, "")
            tasks.log(task_id, "完成：" + report.get("kind", "") + " → " + instance.meta.name)
            tasks.log(task_id, f"端口 {port}（RCON {rcon}）")

        return _spawn("convert" if convert else "pack", label, body_fn)

    @app.post("/api/pack/convert")
    def api_pack_convert(body: dict[str, Any]) -> dict[str, Any]:
        uid = str(body.get("upload") or "").strip()
        if not uid:
            raise HTTPException(status_code=400, detail="缺少 upload")
        from . import convert as convert_mod

        archive = _upload_path(uid)
        side = archive.with_suffix(".name")
        pretty = side.read_text(encoding="utf-8").strip() if side.is_file() else archive.stem
        name = str(body.get("name") or (pretty.rsplit(".", 1)[0] or archive.stem))
        memory = str(body.get("memory") or settings.memory)
        with_worlds = bool(body.get("with_worlds", False))
        convert = bool(body.get("convert", True))
        port, rcon = _free_server_port(int(body["port"]) if body.get("port") else None)
        label = ("转换客户端包 " if convert else "安装服务包 ") + name

        def body_fn(task_id: str) -> None:
            instance, report = install_from_pack(
                settings,
                archive,
                name=name,
                memory=memory,
                port=port,
                with_worlds=with_worlds,
                convert=convert,
                minecraft=str(body.get("mc") or "").strip() or None,
                loader=str(body.get("loader") or "").strip() or None,
                accept_eula=True,
                log=lambda m: tasks.log(task_id, m),
            )
            instance.meta.rcon_port = rcon
            instance.meta.rcon_password = random_password()
            instance.save()
            tasks.log(task_id, "")
            tasks.log(task_id, "完成：" + report.get("kind", "") + " → " + instance.meta.name)
            tasks.log(task_id, f"端口 {port}（RCON {rcon}）")

        return _spawn("convert" if convert else "pack", label, body_fn)

    @app.post("/api/install")
    def api_install(body: dict[str, Any]) -> dict[str, Any]:
        slug = str(body.get("slug") or "").strip()
        if not slug:
            raise HTTPException(status_code=400, detail="缺少整合包 slug")
        name = str(body.get("name") or slug)
        label = f"安装 {slug}"
        memory = str(body.get("memory") or settings.memory)
        port = body.get("port")
        version = body.get("version") or None
        from . import crash as crash_mod

        try:
            memory = crash_mod.normalize_memory(memory)
        except crash_mod.HeapError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        def body_fn(task_id: str) -> None:
            install_modpack(
                settings,
                slug,
                version=version,
                name=name,
                memory=memory,
                port=int(port) if port else None,
                accept_eula=True,
                log=lambda m: tasks.log(task_id, m),
            )
            tasks.log(task_id, "")
            tasks.log(task_id, f"完成，启动命令: mcauto start {name} --accept-eula")

        return _spawn("install", label, body_fn)

    @app.post("/api/server")
    def api_server(body: dict[str, Any]) -> dict[str, Any]:
        kind = str(body.get("kind") or "paper")
        mc = str(body.get("mc") or "").strip()
        if not mc:
            raise HTTPException(status_code=400, detail="缺少 MC 版本")
        name = str(body.get("name") or f"{kind}-{mc}")
        memory = str(body.get("memory") or settings.memory)
        port = body.get("port")
        want_recommend = bool(body.get("recommend", True))
        from . import crash as crash_mod

        try:
            memory = crash_mod.normalize_memory(memory)
        except crash_mod.HeapError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        def body_fn(task_id: str) -> None:
            install_vanilla_server(
                settings,
                mc,
                kind=kind,
                name=name,
                memory=memory,
                port=int(port) if port else None,
                accept_eula=True,
                log=lambda m: tasks.log(task_id, m),
            )
            if not want_recommend:
                return
            # 装完顺手把"必装"的那几个塞进去：纯净端第一次开服最缺的就是这些
            from . import recommend as recommend_mod

            inst = _instance_or_404(settings, name)
            plan = recommend_mod.for_instance(inst, settings)
            required = [i["slug"] for i in plan["items"] if i.get("required") and not i.get("installed")]
            if not required:
                return
            tasks.log(task_id, "")
            tasks.log(task_id, f"顺手装 {len(required)} 个推荐{'插件' if plan['kind'] == 'plugin' else '模组'}：")
            for slug in required:
                try:
                    result = recommend_mod.install(inst, slug, log=lambda m: tasks.log(task_id, m))
                    tasks.log(task_id, f"   {'已装过' if result.get('skipped') else '装上了'}：{result.get('file')}")
                except (RuntimeError, OSError) as exc:
                    tasks.log(task_id, f"   {slug} 失败：{exc}")
            tasks.log(task_id, "推荐装完了。「插件」页还有更多可以自己挑。")

        return _spawn("server", f"安装 {kind} {mc}", body_fn)

    @app.post("/api/instances/{name}/update")
    def api_update(name: str, body: dict[str, Any]) -> dict[str, Any]:
        inst = _instance_or_404(settings, name)

        def body_fn(task_id: str) -> None:
            update_instance(
                settings,
                inst,
                version=body.get("version") or None,
                clean_removed=bool(body.get("clean_removed", True)),
                log=lambda m: tasks.log(task_id, m),
            )

        return _spawn("update", f"更新 {name}", body_fn)

    @app.get("/api/tasks")
    def api_tasks() -> list[dict[str, Any]]:
        return tasks.recent()

    @app.get("/api/tasks/{task_id}")
    def api_task(task_id: str) -> dict[str, Any]:
        """只回最近 60 行（``tail``）。安装日志能到几千行，前端每次都要全量传输
        既慢又没必要——用户盯的是最后几行。"""
        task = tasks.get(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="没有这个任务")
        task.pop("lines", None)
        return task

    # -- 地图存档 ------------------------------------------------------

    @app.get("/api/instances/{name}/worlds")
    def api_worlds(name: str) -> dict[str, Any]:
        from . import worlds as worlds_mod

        inst = _instance_or_404(settings, name)
        exports_dir = Path(inst.path) / "exports"
        exports: list[dict[str, Any]] = []
        if exports_dir.is_dir():
            for path in sorted(exports_dir.glob("*.zip"), key=lambda p: p.stat().st_mtime, reverse=True):
                try:
                    stat = path.stat()
                except OSError:
                    continue
                exports.append({"file": path.name, "bytes": stat.st_size, "mtime": stat.st_mtime})
        return {
            "level_name": worlds_mod.level_name_of(inst),
            "worlds": worlds_mod.list_worlds(inst),
            "exports": exports,
            "client_saves_dir": str(worlds_mod.client_saves_dir() or ""),
            "running": inst.running,
        }

    @app.post("/api/instances/{name}/worlds/export")
    def api_worlds_export(name: str, body: dict[str, Any]) -> dict[str, Any]:
        from . import worlds as worlds_mod

        inst = _instance_or_404(settings, name)
        world = str(body.get("world") or worlds_mod.level_name_of(inst))
        label = f"导出存档 {world}"

        def body_fn(task_id: str) -> None:
            result = worlds_mod.export_client(
                inst, world, log=lambda m: tasks.log(task_id, m)
            )
            tasks.log(task_id, f"完成：{result['name']}（{result['files']} 个文件）")
            tasks.log(task_id, "在「下载」里点它就能存到本机 .minecraft/saves/")

        return _spawn("world", label, body_fn)

    @app.get("/api/instances/{name}/worlds/download/{filename}")
    def api_worlds_download(name: str, filename: str):
        from fastapi.responses import FileResponse

        inst = _instance_or_404(settings, name)
        target = Path(inst.path) / "exports" / Path(filename).name
        if not target.is_file():
            raise HTTPException(status_code=404, detail="没有这个存档包")
        return FileResponse(
            target, media_type="application/zip", filename=target.name
        )

    @app.delete("/api/instances/{name}/worlds/export/{filename}")
    def api_worlds_export_delete(name: str, filename: str) -> dict[str, Any]:
        inst = _instance_or_404(settings, name)
        target = Path(inst.path) / "exports" / Path(filename).name
        if not target.is_file():
            raise HTTPException(status_code=404, detail="没有这个存档包")
        target.unlink()
        return {"ok": True}

    @app.post("/api/instances/{name}/worlds/import")
    def api_worlds_import(name: str, body: dict[str, Any]) -> dict[str, Any]:
        from . import worlds as worlds_mod

        inst = _instance_or_404(settings, name)
        source = str(body.get("file") or "").strip()
        if not source:
            raise HTTPException(status_code=400, detail="缺少 file（服务器上存档包的路径或 exports 里的名字）")
        candidate = Path(source)
        if not candidate.is_absolute():
            candidate = Path(inst.path) / "exports" / candidate.name
        if not candidate.is_file():
            raise HTTPException(status_code=404, detail=f"找不到 {candidate.name}")
        target_name = body.get("as") or None
        label = f"导入存档 {candidate.name}"

        def body_fn(task_id: str) -> None:
            result = worlds_mod.import_client(
                inst, candidate, name=target_name, log=lambda m: tasks.log(task_id, m)
            )
            tasks.log(task_id, f"完成：{result['world']}")
            if result.get("note"):
                tasks.log(task_id, result["note"])
            if result.get("backup"):
                tasks.log(task_id, f"旧世界备份：{result['backup']}")

        return _spawn("world", label, body_fn)

    @app.post("/api/instances/{name}/worlds/upload")
    async def api_worlds_upload(name: str, request: Request) -> dict[str, Any]:
        """把浏览器选中的 zip 原样收下来（走裸 body，避免 multipart 依赖）。

        前端用 ``fetch(url, {method:'POST', body:file})`` 直接发文件字节，
        ``?filename=xxx.zip`` 带名字。省掉 python-multipart 这个额外依赖。
        """
        inst = _instance_or_404(settings, name)
        raw_name = request.query_params.get("filename") or "upload.zip"
        safe = Path(raw_name).name
        if not safe.lower().endswith(".zip"):
            raise HTTPException(status_code=400, detail="只收 .zip")
        directory = Path(inst.path) / "imports"
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / f"{time.strftime('%Y%m%d-%H%M%S')}-{safe}"
        data = await request.body()
        if not data:
            raise HTTPException(status_code=400, detail="收到的是空文件")
        target.write_bytes(data)
        return {"ok": True, "file": str(target), "bytes": len(data), "name": target.name}

    @app.post("/api/instances/{name}/worlds/level-name")
    def api_worlds_level_name(name: str, body: dict[str, Any]) -> dict[str, Any]:
        from .manager import write_properties

        inst = _instance_or_404(settings, name)
        world = str(body.get("world") or "").strip()
        if not world:
            raise HTTPException(status_code=400, detail="缺少 world")
        if not (Path(inst.path) / world / "level.dat").is_file():
            raise HTTPException(status_code=400, detail=f"{world} 里没有 level.dat")
        write_properties(Path(inst.path) / "server.properties", {"level-name": world})
        return {"ok": True, "level_name": world, "restart_required": True}

    # -- 插件商城 ------------------------------------------------------

    @app.get("/api/instances/{name}/plugins")
    def api_plugins(name: str) -> dict[str, Any]:
        from . import plugins as plugins_mod

        inst = _instance_or_404(settings, name)
        rows = plugins_mod.list_installed(inst)
        return {
            "plugins": rows,
            "count": len(rows),
            "loader": plugins_mod.server_loader_of(inst),
            "can_install": plugins_mod.can_install_plugins(inst),
            "total_bytes": sum(int(r.get("size") or 0) for r in rows),
        }

    @app.get("/api/plugins/search")
    def api_plugins_search(
        q: str = "",
        loader: str = "",
        mc: str = "",
        limit: int = 20,
        offset: int = 0,
    ) -> dict[str, Any]:
        from . import plugins as plugins_mod

        total, packs = plugins_mod.search(
            q, loader=loader or "any", mc=mc, limit=max(1, min(limit, 50)), offset=max(0, offset)
        )
        return {
            "total": total,
            "packs": [
                {
                    "slug": p.slug,
                    "id": p.id,
                    "title": p.title,
                    "description": p.description,
                    "downloads": p.downloads,
                    "follows": p.follows,
                    "loaders": p.loaders,
                    "server_side": p.server_side,
                    "icon_url": p.icon_url,
                    "url": f"https://modrinth.com/plugin/{p.slug}",
                }
                for p in packs
            ],
        }

    @app.get("/api/plugins/{slug}")
    def api_plugin_detail(slug: str) -> dict[str, Any]:
        from . import plugins as plugins_mod

        project = modrinth.project(slug)
        versions = modrinth.versions(slug)
        return {
            "slug": project.slug,
            "title": project.title,
            "description": project.description,
            "icon_url": project.icon_url,
            "downloads": project.downloads,
            "loaders": project.loaders,
            "url": f"https://modrinth.com/plugin/{project.slug}",
            "versions": [
                {
                    "id": v.id,
                    "version_number": v.version_number,
                    "version_type": v.version_type,
                    "game_versions": v.game_versions,
                    "loaders": v.loaders,
                    "date": v.date_published,
                }
                for v in versions[:30]
            ],
            "can_install": plugins_mod.PLUGIN_LOADERS,
        }

    @app.post("/api/instances/{name}/plugins/install")
    def api_plugins_install(name: str, body: dict[str, Any]) -> dict[str, Any]:
        from . import plugins as plugins_mod

        inst = _instance_or_404(settings, name)
        slug = str(body.get("slug") or "").strip()
        if not slug:
            raise HTTPException(status_code=400, detail="缺少 slug")
        version = body.get("version") or None
        label = f"安装插件 {slug}"

        def body_fn(task_id: str) -> None:
            result = plugins_mod.install(
                inst, slug, version_id=version, log=lambda m: tasks.log(task_id, m)
            )
            done = "已是最新，跳过" if result.get("skipped") else "完成"
            tasks.log(task_id, f"{done}：{result['file']}")

        return _spawn("plugin", label, body_fn)

    @app.delete("/api/instances/{name}/plugins/{filename}")
    def api_plugins_remove(name: str, filename: str) -> dict[str, Any]:
        from . import plugins as plugins_mod

        inst = _instance_or_404(settings, name)
        try:
            return plugins_mod.remove(inst, filename)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    # -- 开服推荐 ------------------------------------------------------

    @app.get("/api/instances/{name}/recommend")
    def api_recommend(name: str) -> dict[str, Any]:
        from . import recommend as recommend_mod

        inst = _instance_or_404(settings, name)
        return recommend_mod.for_instance(inst, settings)

    @app.post("/api/instances/{name}/recommend/install")
    def api_recommend_install(name: str, body: dict[str, Any]) -> dict[str, Any]:
        from . import recommend as recommend_mod

        inst = _instance_or_404(settings, name)
        slugs = body.get("slugs")
        if isinstance(slugs, str):
            slugs = [slugs]
        slugs = [str(s).strip() for s in (slugs or []) if str(s).strip()]
        if not slugs:
            raise HTTPException(status_code=400, detail="缺少 slugs")
        label = f"装推荐（{len(slugs)} 个）"

        def body_fn(task_id: str) -> None:
            ok = 0
            for slug in slugs:
                tasks.log(task_id, f"→ {slug}")
                try:
                    result = recommend_mod.install(inst, slug, log=lambda m: tasks.log(task_id, m))
                    tasks.log(task_id, f"   {'已装过' if result.get('skipped') else '装上了'}：{result.get('file')}")
                    ok += 1
                except (RuntimeError, OSError) as exc:
                    tasks.log(task_id, f"   失败：{exc}")
            tasks.log(task_id, f"共成功 {ok}/{len(slugs)}")

        return _spawn("recommend", label, body_fn)

    # -- 版本（Paper/Purpur/Vanilla）----------------------------------

    @app.get("/api/versions")
    def api_versions(kind: str = "paper") -> dict[str, Any]:
        from . import loaders as loaders_mod

        kind = (kind or "paper").lower()
        try:
            if kind == "purpur":
                versions = loaders_mod.purpur_versions()
            elif kind == "vanilla":
                versions = [v["id"] for v in loaders_mod.mojang_versions()]
            else:
                versions = loaders_mod.paper_versions()
        except (RuntimeError, OSError, ValueError) as exc:
            raise HTTPException(status_code=502, detail=f"取版本列表失败：{exc}") from exc
        return {"kind": kind, "versions": versions}

    @app.get("/api/versions/{mc}")
    def api_version_builds(mc: str, kind: str = "paper") -> dict[str, Any]:
        from . import http as http_mod
        from .config import PAPER_FILL, PURPUR_API

        kind = (kind or "paper").lower()
        try:
            if kind == "purpur":
                info = http_mod.get_json(f"{PURPUR_API}/purpur/{mc}", timeout=30)
                builds = info.get("builds") or {}
                return {
                    "kind": kind,
                    "mc": mc,
                    "builds": [{"id": str(b), "channel": "default"} for b in (builds.get("all") or [])][-40:],
                    "latest": str((info.get("builds") or {}).get("latest") or ""),
                }
            raw = http_mod.get_json(f"{PAPER_FILL}/projects/paper/versions/{mc}/builds", timeout=30)
        except (RuntimeError, OSError, ValueError) as exc:
            raise HTTPException(status_code=502, detail=f"取构建列表失败：{exc}") from exc
        builds = [
            {
                "id": str(b.get("id")),
                "channel": b.get("channel") or "STABLE",
                "time": b.get("time") or "",
            }
            for b in sorted(raw or [], key=lambda b: int(b.get("id") or 0), reverse=True)
        ]
        return {"kind": kind, "mc": mc, "builds": builds[:40], "latest": builds[0]["id"] if builds else ""}

    @app.post("/api/instances/{name}/version")
    def api_set_version(name: str, body: dict[str, Any]) -> dict[str, Any]:
        from . import loaders as loaders_mod

        inst = _instance_or_404(settings, name)
        kind = str(body.get("kind") or "").strip().lower()
        mc = str(body.get("mc") or "").strip()
        if kind not in ("paper", "purpur", "vanilla"):
            raise HTTPException(
                status_code=400,
                detail="现在只支持 paper / purpur / vanilla 三种换法（Fabric/NeoForge 的版本跟着整合包走）",
            )
        if not mc:
            raise HTTPException(status_code=400, detail="缺少 mc")
        if inst.running:
            raise HTTPException(status_code=409, detail="先停止服务器再换版本：换的是启动器 jar 和库文件")
        old = f"{inst.meta.loader} {inst.meta.minecraft}"
        label = f"{name} 换到 {kind} {mc}"

        def body_fn(task_id: str) -> None:
            log = lambda m: tasks.log(task_id, m)  # noqa: E731
            log(f"原来：{old}")
            log(f"目标：{kind} {mc}")
            # 旧启动器 jar 先挪进 backups/，万一新版跑不起来还能手动换回去
            keep = Path(inst.path) / "backups"
            keep.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            for jar in ("paper.jar", "purpur.jar", "server.jar"):
                src = Path(inst.path) / jar
                if src.is_file():
                    src.replace(keep / f"{jar}.bak-{stamp}")
                    log(f"  旧 {jar} 已备份")
            try:
                launcher = loaders_mod.install_loader(
                    kind, Path(inst.path), mc, None, java=Path(inst.meta.java), log=log
                )
            except (RuntimeError, OSError, ValueError) as exc:
                log(f"失败：{exc}")
                raise
            inst.meta.loader = launcher.kind
            inst.meta.minecraft = mc
            inst.meta.loader_version = launcher.version
            inst.meta.launcher = {
                "kind": launcher.kind,
                "version": launcher.version,
                "args": list(launcher.args),
                "jvm_flags": list(launcher.jvm_flags),
                "notes": getattr(launcher, "notes", ""),
            }
            inst.save()
            log(f"完成：现在是 {launcher.kind} {launcher.version}")
            log("世界存档没动；如果新版本不认旧世界的 DataVersion，原版会给出提示")

        return _spawn("version", label, body_fn)

    return app


# ---------------------------------------------------------------- 启动


def _update_probe(settings: Any) -> None:
    """启动后在后台问一次"有没有新版本"。

    为什么不在请求里做：面板第一次打开就要出图，不能为了查版本卡住首屏。
    策略来自 `settings.auto_update`：
      off      完全不查
      notify   只查（默认）——面板/客户端自己提示
      download 查到就顺手下到 .mcauto-update（仍然要用户自己双击 apply-update 才换包）
    """
    try:
        mode = update_mod.auto_update_mode(settings)
        if mode == "off":
            return
        info = update_mod.check(settings)
        if mode == "download" and info.get("newer") and info.get("asset"):
            pack_root = update_mod.pack_root_from_vendor()
            update_mod.apply(info, pack_root)
    except Exception:  # noqa: BLE001 - 后台探测永远不许影响主流程
        return


def _start_update_probe(settings: Any) -> None:
    import threading as _threading

    _threading.Thread(target=_update_probe, args=(settings,), name="mcauto-update-probe", daemon=True).start()


def serve(
    settings: Settings | None = None,
    host: str = "127.0.0.1",
    port: int = 8412,
    *,
    supervise: bool = True,
) -> None:
    """跑起来。没有 uvicorn 就给一句人话，而不是 ImportError 堆栈。

    ``supervise=True`` 时同时起托管守护进程：面板和托管是同一个进程，好处是
    只占一个计划任务、日志在一处、Ctrl+C 一起退；坏处是面板崩了托管也停，
    所以真正的生产环境应该用 ``mcauto host run`` 单跑托管（见 --headless）。
    """
    settings = settings or load_settings()
    try:
        import uvicorn
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError(
            "网页面板需要 fastapi + uvicorn：\n"
            "  pip install 'mcauto[web]'\n"
            "或者：pip install fastapi uvicorn"
        ) from exc

    sup = None
    if supervise:
        from .host import Supervisor

        sup = Supervisor(settings, echo=True)
        sup.start_background()

    app = create_app(settings, supervisor=sup)
    token = os.environ.get("MCAUTO_TOKEN", "").strip()
    shown = host if host not in ("0.0.0.0", "::") else "<本机IP>"
    print(f"mcauto 面板  http://{shown}:{port}")
    if sup is not None:
        print("  托管守护进程：已同时启动（自动重启 / 定时重启 / 自动备份按各服务器策略执行）")
    if host in ("0.0.0.0", "::"):
        if token:
            print(f"  访问令牌: 打开时在 URL 后加 ?token={token}")
        else:
            print("  ⚠ 监听 0.0.0.0 且没设 MCAUTO_TOKEN —— 任何能连到端口的人都能启停/删除服务器！")
            print("    先 export MCAUTO_TOKEN=$(python3 -c \"import secrets;print(secrets.token_urlsafe(24))\")")
    # 关掉 access log：面板每秒都在轮询，打日志既没用又占 CPU
    uvicorn.run(app, host=host, port=port, log_level="warning", access_log=False)
