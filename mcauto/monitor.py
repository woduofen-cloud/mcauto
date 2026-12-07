"""Management of the optional, detached mcauto-monitor executable."""
from __future__ import annotations

import copy
import csv
import hashlib
import http.client
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from . import __version__
from .config import Settings
from .manager import pid_alive

MONITOR_REPO = "woduofen-cloud/mcauto"
MONITOR_TAG = f"v{__version__}"
MONITOR_RELEASE_URL = f"https://api.github.com/repos/{MONITOR_REPO}/releases/tags/{MONITOR_TAG}"
_MAX_ASSET_BYTES = 512 * 1024 * 1024


def monitor_asset_name() -> str:
    machine = platform.machine().lower()
    if os.name == "nt" and machine in ("amd64", "x86_64", "x64"):
        return f"mcauto-monitor-{MONITOR_TAG}-windows-x64.exe"
    if sys.platform == "linux" and machine in ("x86_64", "amd64"):
        return f"mcauto-monitor-{MONITOR_TAG}-linux-x86_64"
    if sys.platform == "linux" and machine in ("aarch64", "arm64"):
        return f"mcauto-monitor-{MONITOR_TAG}-linux-arm64"
    raise RuntimeError("当前平台不在监控程序发布范围内（支持 Windows x64、Linux x86_64、Linux ARM64）")

def _release_json() -> dict[str, Any]:
    request = urllib.request.Request(MONITOR_RELEASE_URL, headers={"Accept": "application/vnd.github+json", "User-Agent": "mcauto"})
    with urllib.request.urlopen(request, timeout=30) as response:
        data = json.loads(response.read(1 << 20).decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("GitHub 返回格式无效")
    return data

def _download_asset(url: str, target: Path, digest: str, size: int) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "mcauto"})
    hasher = hashlib.sha256()
    total = 0
    with urllib.request.urlopen(request, timeout=180) as response, target.open("wb") as handle:
        while chunk := response.read(1 << 20):
            total += len(chunk)
            if total > size:
                raise ValueError("监控程序下载大小校验失败")
            hasher.update(chunk)
            handle.write(chunk)
    if total != size:
        raise ValueError("监控程序下载大小校验失败")
    if hasher.hexdigest() != digest.lower():
        raise ValueError("监控程序 SHA-256 校验失败")


DEFAULTS = {
    "interval_seconds": 10, "tps_threshold": 15, "low_samples": 3,
    "startup_timeout_seconds": 900, "alert_settings": {},
    "auth_alerts": False, "repeated_plugin_alerts": [],
    "pushplus": {"token": "", "topic": ""},
    "smtp": {"host": "", "port": 465, "mode": "tls", "username": "", "password": "", "sender": "", "recipient": ""},
}
CHANNELS = ("pushplus", "smtp")
ALERT_LABELS = {
    "crash": "意外退出", "low_tps": "持续低 TPS", "start_failed": "启动失败",
    "start_timeout": "启动超时", "oom": "JVM 内存耗尽", "save_failed": "存档写入失败",
    "world_corrupt": "主存档损坏或读取失败", "auth": "Mojang 鉴权持续不可用",
    "plugin": "插件 / Mod 重复异常",
}
_SECRET = {"pushplus": "token", "smtp": "password"}


class _StartupUnconfirmed(RuntimeError):
    pass


def _process_alive(pid: int) -> bool:
    if not pid_alive(pid):
        return False
    if sys.platform == "linux":
        try:
            # Closed process handles and sockets do not keep a Unix zombie running.
            if Path(f"/proc/{pid}/stat").read_bytes().rsplit(b")", 1)[-1].split()[:1] == [b"Z"]:
                return False
        except OSError:
            pass
    return True


def _private_directory(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "nt":
        if path.stat().st_mode & 0o077:
            raise RuntimeError("监控目录权限过宽，请设置为仅当前账户可访问（chmod 700）")
        return
    # Windows before Python 3.13 ignores mkdir's mode; explicitly protect inherited files.
    try:
        flags = subprocess.CREATE_NO_WINDOW
        current = subprocess.check_output(["whoami.exe", "/user", "/fo", "csv", "/nh"],
                                          creationflags=flags, timeout=5)
        _, sid = next(csv.reader([current.decode(errors="replace").strip()]))
        if not sid.startswith("S-1-") or any(not part.isdecimal() for part in sid[4:].split("-")):
            raise ValueError
        subprocess.run(["icacls.exe", str(path), "/inheritance:r", "/grant:r", f"*{sid}:(OI)(CI)F",
                        "*S-1-5-18:(OI)(CI)F", "*S-1-5-32-544:(OI)(CI)F"], check=True, timeout=5,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
    except (OSError, subprocess.SubprocessError, ValueError, StopIteration) as exc:
        raise RuntimeError("无法保护监控目录凭据，请检查当前账户的目录权限") from exc


def _read(path: Path) -> dict[str, Any] | None:
    try:
        with path.open(encoding="utf-8") as handle:
            data = handle.read(65537)
    except FileNotFoundError:
        return None
    except UnicodeError as exc:
        raise RuntimeError(f"无法读取监控文件 {path.name}：编码无效") from exc
    try:
        out = json.loads(data) if len(data) <= 65536 else None
        if isinstance(out, dict):
            return out
    except ValueError:
        pass
    raise RuntimeError(f"无法读取监控文件 {path.name}：JSON 格式无效")


def _merge(config: dict[str, Any], changes: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(config)
    for key, value in changes.items():
        if key not in DEFAULTS:
            raise ValueError("存在不支持的监控设置")
        if key == "alert_settings":
            if not isinstance(value, dict) or len(value) > 256:
                raise ValueError("实例告警设置无效")
            normalized = {}
            for name, settings in value.items():
                if (not isinstance(name, str) or not name.isascii() or not name or len(name) > 64
                        or name[0] in ".-" or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-" for c in name)):
                    raise ValueError("实例告警设置无效")
                if not isinstance(settings, dict) or settings.keys() - ALERT_LABELS.keys():
                    raise ValueError("实例告警设置无效")
                if any(type(enabled) is not bool for enabled in settings.values()):
                    raise ValueError("实例告警设置无效")
                normalized[name] = dict(settings)
            result[key] = normalized
        elif key in CHANNELS:
            if not isinstance(value, dict) or value.keys() - DEFAULTS[key].keys():
                raise ValueError(f"{key} 通知设置无效")
            result[key].update(value)
        else:
            result[key] = value
    return result


def _effective_alert_settings(config: dict[str, Any], instances: list[str]) -> dict[str, dict[str, bool]]:
    settings = config["alert_settings"]
    plugins = set(config["repeated_plugin_alerts"])
    return {
        name: {kind: settings.get(name, {}).get(kind, default) for kind, default in {
            **dict.fromkeys(ALERT_LABELS, True), "auth": config["auth_alerts"], "plugin": name in plugins,
        }.items()}
        for name in dict.fromkeys([*instances, *settings])
    }


def _public(config: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(config)
    for channel, key in _SECRET.items():
        result[channel][key + "_set"] = bool(result[channel].pop(key, None))
    return result


def _atomic(path: Path, payload: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".monitor-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


class Monitor:
    def __init__(self, settings: Settings):
        self.home = settings.data_dir.resolve()
        self.directory = self.home / "monitor"
        self.config_path = self.directory / "config.json"
        self.control_path = self.directory / "control.json"
        self.binary = self.home / "bin" / ("mcauto-monitor.exe" if os.name == "nt" else "mcauto-monitor")

    @contextmanager
    def _locked(self):
        _private_directory(self.directory)
        fd = os.open(self.directory / "manage.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise RuntimeError("另一个监控管理操作正在执行，请稍后重试") from exc
            yield
        finally:
            os.close(fd)

    def _config(self) -> dict[str, Any]:
        return _merge(DEFAULTS, _read(self.config_path) or {})

    def _control(self) -> dict[str, Any] | None:
        data = _read(self.control_path)
        if data is not None and (
            type(data.get("pid")) is not int or not 0 < data["pid"] < 2**31
            or type(data.get("port")) is not int or not 0 < data["port"] < 65536
            or not isinstance(data.get("token"), str) or not data["token"].isascii()
            or not all(c.isalnum() or c in "-_" for c in data["token"])
            or not data["token"]
        ):
            raise RuntimeError("监控控制文件无效")
        return data

    @staticmethod
    def _request(control: dict[str, Any], method: str, path: str) -> dict[str, Any]:
        conn = http.client.HTTPConnection("127.0.0.1", control["port"], timeout=2)
        try:
            conn.request(method, path, headers={"Authorization": "Bearer " + control["token"]})
            with conn.getresponse() as response:
                if response.status != 200:
                    raise RuntimeError("监控进程拒绝本地控制请求")
                payload = response.read(65536)
                if not payload and path == "/stop":
                    return {}
                data = json.loads(payload)
                if not isinstance(data, dict):
                    raise ValueError
                return data
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise RuntimeError("无法连接本地监控进程") from exc
        finally:
            conn.close()

    def _running(self) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        control = self._control()
        if control is None:
            return None, {}
        if not _process_alive(control["pid"]):
            return None, {}
        status = self._request(control, "GET", "/status")
        if status.get("running") is not True or status.get("pid") != control["pid"]:
            raise RuntimeError("无法确认本地监控进程身份")
        return control, status

    def status(self) -> dict[str, Any]:
        control, status = self._running()
        config = self._config()
        instances = self.instances()
        # Only expose explicitly public status fields, never control data.
        return {"installed": self.binary.is_file(), "running": control is not None,
                "pid": status.get("pid"), "configured": self.config_path.is_file(),
                "plugin_incidents": status.get("plugin_incidents", []),
                "instances": instances,
                "alert_settings": _effective_alert_settings(config, instances),
                "alert_labels": ALERT_LABELS,
                "config": _public(config)}

    def instances(self) -> list[str]:
        root = self.home / "servers"
        if not root.is_dir():
            return []
        return sorted(p.name for p in root.iterdir() if p.is_dir() and not p.is_symlink()
                      and (p / "mcauto.json").is_file() and 0 < len(p.name) <= 64
                      and p.name[0] not in ".-" and p.name.isascii()
                      and all(c.isalnum() or c in "._-" for c in p.name))

    def _require_binary(self) -> None:
        if not self.binary.is_file():
            raise RuntimeError("未安装选装组件。请先运行 mcauto monitor install 从当前 Release 安装")

    def install_release(self) -> dict[str, Any]:
        name = monitor_asset_name()
        try:
            release = _release_json()
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"读取 GitHub 监控发布信息失败：{exc}") from exc
        if release.get("tag_name") != MONITOR_TAG:
            raise RuntimeError(f"GitHub 返回的发布版本与 {MONITOR_TAG} 不一致")
        assets = release.get("assets")
        if not isinstance(assets, list):
            raise RuntimeError("GitHub 监控发布资产清单无效")
        asset = next((item for item in assets if isinstance(item, dict) and item.get("name") == name), {})
        digest = asset.get("digest")
        size = asset.get("size")
        url = f"https://github.com/{MONITOR_REPO}/releases/download/{MONITOR_TAG}/{name}"
        if (not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-fA-F]{64}", digest)
                or type(size) is not int or not 0 < size <= _MAX_ASSET_BYTES
                or asset.get("browser_download_url") != url):
            raise RuntimeError(f"当前版本的 GitHub Release 缺少已校验监控资产：{name}")
        _private_directory(self.directory)
        fd, tmp_name = tempfile.mkstemp(dir=self.directory, prefix=".monitor-download-")
        os.close(fd)
        tmp = Path(tmp_name)
        try:
            _download_asset(url, tmp, digest[7:], size)
            self._install_file(tmp)
        finally:
            tmp.unlink(missing_ok=True)
        return {"version": MONITOR_TAG, "asset": name, "digest": digest}

    def _install_file(self, source: Path) -> None:
        with self._locked():
            if self._running()[0]:
                raise RuntimeError("监控正在运行，停止后再更新组件")
            self.binary.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.binary.parent, prefix=".monitor-")
            os.close(fd)
            try:
                shutil.copyfile(source, tmp)
                os.chmod(tmp, 0o755)
                os.replace(tmp, self.binary)
            finally:
                Path(tmp).unlink(missing_ok=True)

    def install(self, binary: Path) -> None:
        src = binary.expanduser().resolve(strict=True)
        if not src.is_file() or (os.name == "nt" and src.suffix.lower() != ".exe"):
            raise ValueError("请指定为本系统构建的监控可执行文件")
        with self._locked():
            if self._running()[0]:
                raise RuntimeError("监控正在运行，停止后再更新组件")
            if src == self.binary.resolve():
                return
            self.binary.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.binary.parent, prefix=".monitor-")
            os.close(fd)
            try:
                shutil.copyfile(src, tmp)
                os.chmod(tmp, 0o755)
                os.replace(tmp, self.binary)
            finally:
                Path(tmp).unlink(missing_ok=True)

    @staticmethod
    def _encode(config: dict[str, Any]) -> bytes:
        blob = (json.dumps(config, ensure_ascii=False, allow_nan=False, indent=2) + "\n").encode()
        if len(blob) > 65536:
            raise ValueError("监控配置过大")
        return blob

    def _invoke(self, args: list[str], config: dict[str, Any]) -> dict[str, Any]:
        self._require_binary()
        try:
            proc = subprocess.run([str(self.binary), *args], input=self._encode(config),
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20,
                                  creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("监控程序操作超时") from exc
        try:
            out = json.loads(proc.stdout)
            if isinstance(out, dict) and isinstance(out.get("detail"), str):
                return {"ok": proc.returncode == 0 and out.get("ok") is True,
                        "detail": out["detail"][:500]}
        except ValueError:
            pass
        raise RuntimeError("无法读取监控程序的响应，请检查二进制版本")

    def test(self, channel: str, changes: dict[str, Any] | None = None) -> dict[str, Any]:
        if channel not in CHANNELS:
            raise ValueError("指定 PushPlus 或邮件渠道")
        result = self._invoke(["test", "--channel", channel], _merge(self._config(), changes or {}))
        if not result["ok"]:
            raise RuntimeError(result["detail"])
        return result

    def _stop(self, control: dict[str, Any]) -> None:
        self._request(control, "POST", "/stop")
        deadline = time.monotonic() + 15
        while _process_alive(control["pid"]):
            if time.monotonic() >= deadline:
                break
            # Wait before reopening the file. Windows readers can block the
            # monitor's final deletion because Python does not share delete.
            time.sleep(0.1)
        else:
            current = self._control()
            if current and current != control:
                raise RuntimeError("监控进程在停止时被其他管理器重启")
            return
        raise RuntimeError("等待监控正常停止超时，未替换配置")

    def stop(self) -> None:
        with self._locked():
            control, _ = self._running()
            if control:
                self._stop(control)

    def _start(self) -> None:
        self._require_binary()
        if not self.config_path.is_file():
            raise RuntimeError("请先完成监控配置向导")
        kwargs: dict[str, Any] = {"start_new_session": True} if os.name != "nt" else {
            "creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
        }
        # Opening the monitor log only at startup (truncate) bounds old logs across restarts.
        fd = os.open(self.directory / "agent.log", os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as log:
            proc = subprocess.Popen([str(self.binary), "run", "--home", str(self.home)],
                                    stdin=subprocess.DEVNULL, stdout=log, stderr=log, **kwargs)
        threading.Thread(target=proc.wait, name="mcauto-monitor-reaper", daemon=True).start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError("监控程序启动失败，请查看 monitor/agent.log")
            control = self._control()
            if control and control["pid"] == proc.pid:
                try:
                    _, status = self._running()
                except RuntimeError:
                    pass
                else:
                    if status.get("pid") == proc.pid:
                        return
            time.sleep(0.1)
        raise _StartupUnconfirmed("未能确认监控进程启动，请查看 monitor/agent.log")

    def start(self) -> None:
        with self._locked():
            if not self._running()[0]:
                self._start()

    def save(self, changes: dict[str, Any]) -> dict[str, Any]:
        with self._locked():
            old = _read(self.config_path)
            new = _merge(_merge(DEFAULTS, old or {}), changes)
            checked = self._invoke(["validate"], new)
            if not checked["ok"]:
                raise ValueError(checked["detail"])
            control, _ = self._running()
            if control:
                self._stop(control)
            try:
                _atomic(self.config_path, self._encode(new))
            except OSError as exc:
                if control:
                    self._start()
                raise RuntimeError("写入监控配置失败") from exc
            try:
                self._start()
            except _StartupUnconfirmed:
                raise
            except (OSError, RuntimeError) as exc:
                # Do not replace the configuration of a process that may still be starting.
                state = self._control()
                if state and _process_alive(state["pid"]):
                    raise
                if old is None:
                    self.config_path.unlink(missing_ok=True)
                else:
                    _atomic(self.config_path, self._encode(old))
                if control:
                    self._start()
                raise RuntimeError(f"新配置未能启动监控，已恢复原配置：{exc}") from exc
            return self.status()
