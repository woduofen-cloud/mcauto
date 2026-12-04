"""``.mrpack`` 解析与安装.

mrpack 就是一个 zip，里面固定有两样东西：

    modrinth.index.json   # 文件清单 + 依赖（MC 版本、加载器版本）
    overrides/            # 客户端/服务端共用的配置、KubeJS 脚本、资源包

每个清单项长这样::

    {"path": "mods/krypton-0.2.8.jar",
     "hashes": {"sha1": "...", "sha512": "..."},
     "env": {"client": "required", "server": "required"},
     "downloads": ["https://cdn.modrinth.com/..."],
     "fileSize": 161045}

服务端安装的关键就是 ``env.server``：值为 ``unsupported`` 的（Sodium、Iris、
Presence Footsteps 这类纯客户端 mod）必须跳过，否则 Forge/NeoForge 会在
加载阶段因为缺客户端类而崩服。``overrides/`` 要整个解出来，``client-overrides/``
则完全忽略。
"""

from __future__ import annotations

import json
import shutil
import tempfile
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from . import http

INDEX_NAME = "modrinth.index.json"
OVERRIDES = "overrides"
CLIENT_OVERRIDES = "client-overrides"
SERVER_OVERRIDES = "server-overrides"


@dataclass
class Entry:
    path: str
    sha1: str | None
    sha512: str | None
    size: int
    downloads: list[str]
    client: str
    server: str

    @classmethod
    def from_api(cls, raw: dict[str, Any]) -> "Entry":
        hashes = raw.get("hashes") or {}
        env = raw.get("env") or {}
        return cls(
            path=raw.get("path", ""),
            sha1=hashes.get("sha1"),
            sha512=hashes.get("sha512"),
            size=int(raw.get("fileSize") or 0),
            downloads=list(raw.get("downloads") or []),
            client=env.get("client", "required"),
            server=env.get("server", "required"),
        )


@dataclass
class Index:
    format_version: int
    game: str
    version_id: str
    name: str
    summary: str
    files: list[Entry] = field(default_factory=list)
    dependencies: dict[str, str] = field(default_factory=dict)

    # --- 加载器识别 ---
    @property
    def minecraft(self) -> str:
        return self.dependencies.get("minecraft", "")

    @property
    def loader(self) -> str:
        if "fabric-loader" in self.dependencies:
            return "fabric"
        if "neoforge" in self.dependencies:
            return "neoforge"
        if "forge" in self.dependencies:
            return "forge"
        if "quilt-loader" in self.dependencies:
            return "quilt"
        return "vanilla"

    @property
    def loader_version(self) -> str:
        for key in ("fabric-loader", "neoforge", "forge", "quilt-loader"):
            if key in self.dependencies:
                return self.dependencies[key]
        return ""


def read_index(mrpack: Path | str) -> Index:
    mrpack = Path(mrpack)
    with zipfile.ZipFile(mrpack) as zf:
        try:
            raw = json.loads(zf.read(INDEX_NAME).decode("utf-8"))
        except KeyError as exc:
            raise ValueError(f"{mrpack.name} 不是合法 mrpack：缺少 {INDEX_NAME}") from exc
    files = [Entry.from_api(f) for f in (raw.get("files") or [])]
    return Index(
        format_version=int(raw.get("formatVersion") or 1),
        game=raw.get("game", "minecraft"),
        version_id=raw.get("versionId", ""),
        name=raw.get("name", ""),
        summary=(raw.get("summary") or "").strip(),
        files=files,
        dependencies={k: str(v) for k, v in (raw.get("dependencies") or {}).items()},
    )


def server_entries(index: Index) -> list[Entry]:
    """服务端需要安装的文件（跳过 client 独有）。"""
    return [e for e in index.files if e.server != "unsupported"]


def client_only_entries(index: Index) -> list[Entry]:
    return [e for e in index.files if e.server == "unsupported"]


# ---------------------------------------------------------------- 进度聚合


class _ByteReporter:
    """多线程下载共用一个进度：按已知总字节数聚合。"""

    def __init__(self, total_bytes: int, callback: Callable[[int, int], None] | None) -> None:
        self.total = max(total_bytes, 0)
        self.done = 0
        self.callback = callback
        self._lock = threading.Lock()

    def add(self, n: int) -> None:
        if n <= 0:
            return
        with self._lock:
            self.done += n
            done = self.done
        if self.callback:
            self.callback(done, self.total)


# ---------------------------------------------------------------- 安装


@dataclass
class InstallReport:
    target: Path
    files_installed: int = 0
    files_skipped: int = 0
    files_failed: int = 0
    bytes_downloaded: int = 0
    overrides_extracted: int = 0
    removed: int = 0
    failures: list[tuple[str, str]] = field(default_factory=list)
    index: Index | None = None

    def summary(self) -> str:
        parts = [
            f"mod 文件 {self.files_installed} 个新增",
            f"{self.files_skipped} 个已存在跳过",
        ]
        if self.files_failed:
            parts.append(f"{self.files_failed} 个失败")
        parts.append(f"下载 {self.bytes_downloaded / 1024 / 1024:.1f} MB")
        parts.append(f"覆盖文件 {self.overrides_extracted} 个")
        if self.removed:
            parts.append(f"清理残留 {self.removed} 个")
        return "，".join(parts)


def install_pack(
    mrpack: Path | str,
    target: Path | str,
    *,
    side: str = "server",
    workers: int = 8,
    progress: Callable[[int, int], None] | None = None,
    log: Callable[[str], None] = print,
    clean_removed: bool = False,
) -> InstallReport:
    """把 mrpack 铺到 target 目录。已存在且校验通过的文件不重复下载。"""
    mrpack = Path(mrpack)
    target = Path(target)
    target.mkdir(parents=True, exist_ok=True)

    index = read_index(mrpack)
    entries = server_entries(index) if side == "server" else list(index.files)

    report = InstallReport(target=target, index=index)
    total = sum(e.size for e in entries)
    reporter = _ByteReporter(total, progress)

    # 先算哪些已经就位，把它们的字节直接记进进度，进度条才不会跳
    todo: list[Entry] = []
    for e in entries:
        dest = target / e.path
        if dest.is_file() and http._verify(dest, e.sha1, e.sha512, e.size or None):
            report.files_skipped += 1
            reporter.add(e.size)
        else:
            todo.append(e)

    if todo:
        log(f"  需要下载 {len(todo)} 个文件（{sum(e.size for e in todo) / 1024 / 1024:.1f} MB）")

    lock = threading.Lock()

    def fetch(entry: Entry) -> tuple[Entry, int, str | None]:
        dest = target / entry.path
        last = "没有可用下载地址"
        for url in entry.downloads:
            try:
                before = dest.stat().st_size if dest.is_file() else 0
                http.download(
                    url,
                    dest,
                    sha1=entry.sha1,
                    sha512=entry.sha512,
                    size=entry.size or None,
                    timeout=90,
                    retries=3,
                    progress=False,
                )
                after = dest.stat().st_size if dest.is_file() else 0
                gain = max(after - before, 0) if before else entry.size
                return entry, gain or entry.size, None
            except Exception as exc:  # noqa: BLE001 — 换下一个镜像
                last = f"{type(exc).__name__}: {exc}"
        return entry, 0, last

    if todo:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futures = {pool.submit(fetch, e): e for e in todo}
            for fut in as_completed(futures):
                entry, gained, err = fut.result()
                reporter.add(gained)
                with lock:
                    if err is None:
                        report.files_installed += 1
                        report.bytes_downloaded += gained
                    else:
                        report.files_failed += 1
                        report.failures.append((entry.path, err))

    # --- overrides ---
    report.overrides_extracted = _extract_overrides(mrpack, target, side=side)

    # --- 清理上一版残留（只在显式要求时）---
    if clean_removed and not report.files_failed:
        declared = {e.path.replace("\\", "/") for e in entries}
        removed = 0
        mods_dir = target / "mods"
        if mods_dir.is_dir():
            for f in mods_dir.iterdir():
                if not f.is_file():
                    continue
                rel = f"mods/{f.name}"
                if rel not in declared:
                    f.unlink(missing_ok=True)
                    removed += 1
        report.removed = removed

    return report


def _extract_overrides(mrpack: Path, target: Path, *, side: str) -> int:
    """解压 overrides/（以及 server-overrides/，服务端时）。"""
    prefixes = [OVERRIDES + "/"]
    if side == "server":
        prefixes.append(SERVER_OVERRIDES + "/")
    count = 0
    with zipfile.ZipFile(mrpack) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            name = info.filename
            matched = None
            for pfx in prefixes:
                if name.startswith(pfx):
                    matched = pfx
                    break
            if matched is None:
                continue
            rel = name[len(matched):]
            if not rel or rel.endswith("/"):
                continue
            dest = _safe_join(target, rel)
            if dest is None:
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, dest.open("wb") as out:
                shutil.copyfileobj(src, out)
            count += 1
    return count


def _safe_join(base: Path, rel: str) -> Path | None:
    """拒绝 ../ 逃逸的 zip 条目（zip-slip）。"""
    rel = rel.replace("\\", "/").lstrip("/")
    parts = [p for p in rel.split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        return None
    return base.joinpath(*parts)


# ---------------------------------------------------------------- 对比更新


@dataclass
class Diff:
    added: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not (self.added or self.changed or self.removed)

    def describe(self) -> str:
        return (
            f"新增 {len(self.added)}，变更 {len(self.changed)}，移除 {len(self.removed)}"
        )


def diff_against(index: Index, target: Path, *, side: str = "server") -> Diff:
    """比较 mrpack 清单与磁盘现状（只比较服务端需要的文件）。"""
    entries = server_entries(index) if side == "server" else list(index.files)
    diff = Diff()
    declared = set()
    for e in entries:
        declared.add(e.path)
        dest = target / e.path
        if not dest.is_file():
            diff.added.append(e.path)
        elif not http._verify(dest, e.sha1, e.sha512, e.size or None):
            diff.changed.append(e.path)

    mods_dir = target / "mods"
    if mods_dir.is_dir():
        for f in mods_dir.iterdir():
            if f.is_file() and f"mods/{f.name}" not in declared:
                diff.removed.append(f"mods/{f.name}")
    return diff


def download_mrpack(
    file,
    dest_dir: Path,
    *,
    log: Callable[[str], None] = print,
) -> Path:
    """下载 mrpack 到缓存目录（按版本 id 命名，天然去重）。"""
    from .modrinth import PackFile

    dest = dest_dir / file.filename
    if dest.is_file() and http._verify(dest, file.sha1, file.sha512, file.size or None):
        log(f"  整合包已在缓存中: {dest.name}")
        return dest
    log(f"  下载整合包 {file.filename}（{file.size / 1024 / 1024:.1f} MB）")
    return http.download(
        file.url,
        dest,
        sha1=file.sha1,
        sha512=file.sha512,
        size=file.size or None,
        timeout=180,
        progress=True,
        label=file.filename,
    )


def inspect(mrpack: Path | str) -> dict[str, Any]:
    """看一眼包里有什么，用于 ``mcauto inspect``。"""
    index = read_index(mrpack)
    srv = server_entries(index)
    cli = client_only_entries(index)
    return {
        "name": index.name,
        "version": index.version_id,
        "minecraft": index.minecraft,
        "loader": index.loader,
        "loader_version": index.loader_version,
        "dependencies": index.dependencies,
        "total_files": len(index.files),
        "server_files": len(srv),
        "client_only_files": len(cli),
        "server_bytes": sum(e.size for e in srv),
        "overrides": sorted(
            {n.split("/")[0] for n in zipfile.ZipFile(mrpack).namelist()}
        ),
    }
