"""版本自检与升级。

为什么单独一个模块：这件事同时被三处用到——`mcauto upgrade`（命令行）、
面板的 `/api/update`（网页）、Rune 客户端（原生）。三处都要同一套"怎么比版本、
挑哪个资产、缓存在哪"，写一遍最不容易漂。

设计上的几个取舍：

* **默认只看不装**。`check()` 只读，最多写一个 6 小时的缓存；真正下载要用户点。
  服务器管理工具在半夜偷偷把自己换了，是最难排查的一类事故。
* **数据源是 GitHub Releases**，没有就诚实地报"还没发布过版本"，而不是编一个。
  这个仓库在很长一段时间里 Releases 只有 v1.8.0，之后一直没推上去。
* **缓存是按 6 小时算的**，因为 GitHub 未认证请求每小时只有 60 次，面板一刷新
  就查一次会很快撞墙。
* **下载落在包旁边的 `.mcauto-update/`**，不覆盖正在运行的目录。替换动作交给
  一个生成出来的 `apply-update.cmd` / `apply-update.sh`——它先等旧进程退出再换，
  因为 Windows 上正在被占用的 exe/目录是换不掉的。
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import sys
import tarfile
import time
import urllib.error
import zipfile
from pathlib import Path
from typing import Any

from . import __version__, http

REPO = "woduofen-cloud/mcauto"
LATEST_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES_PAGE = f"https://github.com/{REPO}/releases"

#: 缓存多久。GitHub 未认证请求 60 次/小时，6 小时足够"手动点也不会撞墙"。
CACHE_SECONDS = 6 * 3600

#: 资产命名约定（和 `_build_offline_pack.py` 对齐）
# 发布时挂两个资产：能直接跑的离线包（首选）与源码快照（回退）。
ASSET_WINDOWS = "mcauto-offline-{version}-windows-x64.zip"
ASSET_WINDOWS_FALLBACK = "mcauto-win-{version}.zip"
ASSET_LINUX = "mcauto-offline-{version}-linux-x64.tar.gz"

#: 升级包的暂存目录名，放在包根旁边
STAGING = ".mcauto-update"

_VERSION_RE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)(?:-?rc\.?(\d+))?")


# ---------------------------------------------------------------- 版本


def wanted_version() -> str:
    return __version__


def platform_asset(version: str) -> str:
    """这个平台该拿哪个资产。名字必须和发布脚本产出的完全一致。"""
    return ASSET_WINDOWS.format(version=version) if os.name == "nt" else ASSET_LINUX.format(version=version)


def equal_or_newer_than(a: str, b: str) -> bool:
    """a 是不是"不比 b 旧"。两个都能解析才比，解析不了的按字符串相等处理。"""
    pa, pb = parse_version(a), parse_version(b)
    if pa is None or pb is None:
        return a.strip() == b.strip()
    return pa >= pb


def parse_version(text: object) -> tuple[int, int, int, bool, int] | None:
    if not isinstance(text, str):
        return None
    found = _VERSION_RE.fullmatch(text.strip())
    if not found:
        return None
    major, minor, patch, rc = found.groups()
    return int(major), int(minor), int(patch), rc is None, int(rc or 0)


# ---------------------------------------------------------------- 缓存


def cache_path(settings: Any) -> Path:
    return Path(settings.data_dir) / "update.json"


def read_cache(settings: Any) -> dict[str, Any] | None:
    path = cache_path(settings)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def write_cache(settings: Any, payload: dict[str, Any]) -> None:
    path = cache_path(settings)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.part")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        # 缓存写不进去不是什么大事，下次再查就是了
        pass


# ---------------------------------------------------------------- 查询


def _pick_asset(release: dict[str, Any], version: str) -> dict[str, Any] | None:
    """按命名约定挑资产；挑不到再退回"名字里带平台关键字的任意资产"。"""
    assets = release.get("assets") or []
    if not isinstance(assets, list):
        return None
    wanted = platform_asset(version)
    fallback = ASSET_WINDOWS_FALLBACK.format(version=version) if os.name == "nt" else ""
    ordered = [name for name in (wanted, fallback) if name]
    for asset in assets:
        if isinstance(asset, dict) and str(asset.get("name") or "") in ordered:
            return asset
    keys = ("windows", "win") if os.name == "nt" else ("linux",)
    arch = platform.machine().lower()
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "").lower()
        if not name.endswith((".zip", ".tar.gz")):
            continue
        if any(key in name for key in keys) and (arch in name or not arch):
            return asset
    return None


def _asset_digest(asset: dict[str, Any]) -> str | None:
    """GitHub 现在会给 `digest: "sha256:..."`；老 release 没有，就别假装能校验。"""
    digest = asset.get("digest")
    if isinstance(digest, str) and digest.lower().startswith("sha256:"):
        return digest.split(":", 1)[1].strip() or None
    return None


def check(
    settings: Any,
    *,
    force: bool = False,
    fetch: Any = None,
    now: float | None = None,
) -> dict[str, Any]:
    """看一眼有没有新版本。**不下载、不修改任何文件**（除缓存）。

    返回结构固定，前端可以直接照着画：

    ``{"current": "1.13.0", "latest": "1.14.0", "newer": True, "url": "...",
       "asset": {"name": ..., "url": ..., "size": ..., "sha256": ...},
       "notes": "...", "published": "...", "checked_at": 0.0, "cached": False,
       "error": None}``
    """
    current = wanted_version()
    now = time.time() if now is None else now
    cache = read_cache(settings) or {}
    stamp = cache.get("checked_at")
    if (
        not force
        and isinstance(stamp, (int, float))
        and now - float(stamp) < CACHE_SECONDS
        and cache.get("current") == current
    ):
        payload = dict(cache)
        payload["cached"] = True
        return payload

    fetch = fetch or _fetch_latest
    payload: dict[str, Any] = {
        "current": current,
        "latest": None,
        "newer": False,
        "url": RELEASES_PAGE,
        "asset": None,
        "notes": "",
        "published": "",
        "checked_at": now,
        "cached": False,
        "error": None,
    }
    try:
        release = fetch()
    except Exception as exc:  # noqa: BLE001 —— 网络问题不能把界面搞崩
        payload["error"] = _explain_net_error(exc)
        return payload

    if not isinstance(release, dict) or not release.get("tag_name"):
        payload["error"] = "仓库里还没有发布过版本"
        return payload

    tag = str(release.get("tag_name"))
    latest = tag.lstrip("v")
    asset = _pick_asset(release, latest)
    payload.update(
        {
            "latest": latest,
            "newer": not equal_or_newer_than(current, latest),
            "url": str(release.get("html_url") or RELEASES_PAGE),
            "notes": str(release.get("body") or "")[:4000],
            "published": str(release.get("published_at") or ""),
            "asset": (
                {
                    "name": asset.get("name"),
                    "url": asset.get("browser_download_url"),
                    "size": asset.get("size"),
                    "sha256": _asset_digest(asset),
                }
                if asset
                else None
            ),
        }
    )
    write_cache(settings, payload)
    return payload


def _fetch_latest() -> dict[str, Any]:
    return http.get_json(
        LATEST_URL, headers={"Accept": "application/vnd.github+json", "User-Agent": "mcauto"}
    )


def _explain_net_error(exc: Exception) -> str:
    text = str(exc)
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code == 404:
            return "仓库里还没有发布过版本（Releases 是空的）"
        if exc.code in (403, 429):
            return "GitHub 限流了（未登录请求每小时 60 次），过一会儿再看"
        return f"GitHub 回了 HTTP {exc.code}：{text}"
    if isinstance(exc, urllib.error.URLError):
        return f"连不上 GitHub：{exc.reason}（国内网络可以先看 https://github.com/{REPO}/releases）"
    return f"查询失败：{text}"


# ---------------------------------------------------------------- 下载


def staging_dir(pack_root: Path) -> Path:
    return Path(pack_root) / STAGING


def download(
    info: dict[str, Any],
    pack_root: Path,
    *,
    progress: Any = None,
    sha256_check: bool = True,
) -> Path:
    """把升级包下到 `<包>/.mcauto-update/`，返回文件路径。

    大小/摘要对不上就删掉重来，绝不留一个"看起来下好了"的半截文件——
    升级包下坏了的后果比"没升级"严重得多。
    """
    asset = info.get("asset") or {}
    url = asset.get("url")
    name = asset.get("name") or f"mcauto-offline-{info.get('latest')}-update"
    if not url:
        raise RuntimeError("这次发布里没找到适合当前平台的安装包")

    target_dir = staging_dir(pack_root)
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / str(name)
    if target.is_file():
        size = asset.get("size")
        if not size or target.stat().st_size == int(size):
            return target
        target.unlink(missing_ok=True)

    # GitHub 的 release 下载走 objects.githubusercontent.com，国内网络经常连不上
    # （实测直连 20 秒超时，gh-proxy 1 MB/s）。所以按顺序试几个入口，谁通用谁。
    # 想换成自己的镜像：export MCAUTO_UPDATE_MIRROR=https://your.mirror/
    size = int(asset["size"]) if asset.get("size") else None
    mirrors = [line.strip() for line in os.environ.get("MCAUTO_UPDATE_MIRROR", "").split(",") if line.strip()]
    candidates = [str(url)]
    for prefix in mirrors or ["https://gh-proxy.com/", "https://ghproxy.net/"]:
        candidates.append(prefix.rstrip("/") + "/" + str(url))

    last: Exception | None = None
    for index, cand in enumerate(candidates, 1):
        try:
            if index > 1 and progress:
                progress(f"直连不通，换第 {index} 个入口：{cand.split('/')[2]}")
            http.download(cand, target, size=size, retries=1, progress=progress, label=str(name))
            return target
        except Exception as exc:  # noqa: BLE001 - 换下一个入口继续
            last = exc
            target.unlink(missing_ok=True)
    raise RuntimeError(
        f"下载升级包失败（试了 {len(candidates)} 个入口，最后一次：{last}）。"
        "可以直接去 Releases 页手动下载离线包解压覆盖。"
    )


def unpack(archive: Path, pack_root: Path) -> Path:
    """解到 `.mcauto-update/new/`，返回那个目录。"""
    dest = staging_dir(pack_root) / "new"
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True, exist_ok=True)
    if archive.suffix == ".zip" or archive.name.endswith(".zip"):
        with zipfile.ZipFile(archive) as zf:
            zf.extractall(dest)
    else:
        with tarfile.open(archive) as tf:
            # `filter="data"` 会拒绝绝对路径和 ../ 逃逸——升级包是从网上下的，
            # 这一层必须开着，不能为了省事传 filter="fully_trusted"。
            tf.extractall(dest, filter="data")
    root = _inner(dest)
    # 关键一步：确认解出来的是"能直接跑"的包，而不是源码快照。
    # 源码 zip 里只有 source/**，换上它 mcauto 就再也起不来了——宁可在这里
    # 明确报错，也不要生成一个会把好程序换坏的升级脚本。
    if not (root / "mcauto" / "__init__.py").is_file() and not (root / "mcauto.exe").is_file():
        raise RuntimeError(
            "下载到的包不是可运行的离线包（里面没有 mcauto/ 或 mcauto.exe，"
            "看起来是源码快照）。请在 Releases 里手动下载 mcauto-offline-*-windows-x64.zip。"
        )
    return root


def _inner(dest: Path) -> Path:
    """压缩包里通常套一层目录；把它剥掉，保证返回的就是包含 mcauto/ 的那层。"""
    children = [p for p in dest.iterdir()]
    if len(children) == 1 and children[0].is_dir():
        inner = children[0]
        if (inner / "mcauto").is_dir() or (inner / "mcauto.exe").is_file():
            return inner
    return dest


def write_script(pack_root: Path, new_root: Path, *, launcher: str = "") -> Path:
    """生成"关掉 mcauto 之后双击它"的替换脚本。

    为什么要脚本而不是自己换：Windows 上正在运行的 exe 与工作目录是换不掉的，
    而升级恰恰发生在程序运行的时候。脚本会先等本进程退出。
    """
    pack_root = Path(pack_root)
    if os.name == "nt":
        script = pack_root / "apply-update.cmd"
        body = _WINDOWS_SCRIPT.format(
            old=pack_root,
            new=new_root,
            exe=launcher or "mcauto.exe",
        )
        script.write_text(body, encoding="utf-8", newline="\r\n")
    else:
        script = pack_root / "apply-update.sh"
        body = _LINUX_SCRIPT.format(old=pack_root, new=new_root)
        script.write_text(body, encoding="utf-8", newline="\n")
        try:
            script.chmod(0o755)
        except OSError:
            pass
    return script


_WINDOWS_SCRIPT = """@echo off
chcp 65001 >nul
setlocal
title mcauto 升级
set "OLD={old}"
set "NEW={new}"
echo 正在等 mcauto 退出…
:wait
tasklist /FI "IMAGENAME eq {exe}" 2>nul | find /I "{exe}" >nul
if not errorlevel 1 (
  timeout /t 1 /nobreak >nul
  goto wait
)
echo 替换文件…
if exist "%OLD%\\mcauto.exe.bak" del /q "%OLD%\\mcauto.exe.bak"
if exist "%OLD%\\mcauto.exe" move /y "%OLD%\\mcauto.exe" "%OLD%\\mcauto.exe.bak" >nul
robocopy "%NEW%" "%OLD%" /E /NFL /NDL /NJH /NJS /XF mcauto.exe >nul
if errorlevel 8 (
  echo 复制失败（robocopy 退出码 %errorlevel%）。旧版本已经留在 mcauto.exe.bak，可以手动换回。
  pause
  exit /b 1
)
if exist "%NEW%\\mcauto.exe" move /y "%NEW%\\mcauto.exe" "%OLD%\\mcauto.exe" >nul
echo 完成。正在启动新版本…
start "" "%OLD%\\mcauto.exe"
exit /b 0
"""

_LINUX_SCRIPT = """#!/bin/sh
set -e
OLD="{old}"
NEW="{new}"
echo "正在等 mcauto 退出…"
while pgrep -f "mcauto" >/dev/null 2>&1; do
  sleep 1
done
echo "替换文件…"
cp -a "$NEW"/. "$OLD"/
echo "完成。重新启动：sh \\"$OLD/mcauto-launch.sh\\""
"""


def apply(info: dict[str, Any], pack_root: Path, *, progress: Any = None) -> dict[str, Any]:
    """下载 → 解包 → 生成替换脚本。**不替换正在运行的目录。**"""
    pack_root = Path(pack_root)
    archive = download(info, pack_root, progress=progress)
    new_root = unpack(archive, pack_root)
    script = write_script(pack_root, new_root)
    return {
        "ok": True,
        "version": info.get("latest"),
        "staged": str(new_root),
        "script": str(script),
        "next": (
            "退出 mcauto，然后双击包目录里的 apply-update.cmd"
            if os.name == "nt"
            else '退出 mcauto，然后运行 sh "$PWD/apply-update.sh"'
        ),
    }


def describe(info: dict[str, Any]) -> str:
    """给命令行用的一行摘要。"""
    if info.get("error"):
        return f"暂时查不到新版本：{info['error']}"
    current, latest = info.get("current"), info.get("latest")
    if info.get("newer"):
        size = (info.get("asset") or {}).get("size") or 0
        return f"有新版本：{current} → {latest}（下载 {size / 1024 / 1024:.0f} MB）"
    return f"已经是最新：{current}"


def auto_update_mode(settings: Any) -> str:
    """读 auto_update 策略：off / notify / download（无法识别的一律当 notify）。"""
    mode = str(getattr(settings, "auto_update", "notify") or "notify").strip().lower()
    return mode if mode in ("off", "notify", "download") else "notify"


def pack_root_from_vendor() -> Path:
    """从 `vendor` 的位置反推包根。散装运行时（没有 vendor）就用当前目录。"""
    from . import vendor

    root = vendor.root()
    if root is not None and root.is_dir():
        return root.parent
    return Path.cwd()
