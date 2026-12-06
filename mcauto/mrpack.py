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

import hashlib
import json
import shutil
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Any, Callable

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


@dataclass
class InstallReport:
    target: Path
    files_installed: int = 0
    files_skipped: int = 0
    files_failed: int = 0
    bytes_downloaded: int = 0
    overrides_extracted: int = 0
    diff: Diff = field(default_factory=Diff)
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
        if self.diff.removed:
            parts.append(f"清理残留 {len(self.diff.removed)} 个")
        return "，".join(parts)


def install_pack(
    mrpack: Path | str,
    target: Path | str,
    *,
    side: str = "server",
    workers: int = 8,
    progress: Callable[[int, int], None] | None = None,
    log: Callable[[str], None] = print,
    previous_mods: dict[Path, tuple[str | None, str | None]] | None = None,
) -> InstallReport:
    """把 mrpack 铺到 target 目录。已存在且校验通过的文件不重复下载。"""
    mrpack = Path(mrpack)
    target = Path(target)
    target.mkdir(parents=True, exist_ok=True)

    index = read_index(mrpack)
    entries = _entry_paths(index, side)

    report = InstallReport(target=target, index=index)
    total = sum(e.size for e in entries.values())
    reporter = _ByteReporter(total, progress)

    # 先算哪些已经就位，把它们的字节直接记进进度，进度条才不会跳
    todo: list[tuple[Path, Entry]] = []
    for rel, e in entries.items():
        dest = target / rel
        if dest.is_file() and http._verify(dest, e.sha1, e.sha512, e.size or None):
            report.files_skipped += 1
            reporter.add(e.size)
        else:
            todo.append((rel, e))
            changes = report.diff.changed if dest.is_file() else report.diff.added
            changes.append(rel.as_posix())

    if todo:
        log(f"  需要下载 {len(todo)} 个文件（{sum(e.size for _, e in todo) / 1024 / 1024:.1f} MB）")

    def fetch(rel: Path, entry: Entry) -> tuple[Entry, int, str | None]:
        dest = target / rel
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
            futures = [pool.submit(fetch, rel, e) for rel, e in todo]
            for fut in as_completed(futures):
                entry, gained, err = fut.result()
                reporter.add(gained)
                if err is None:
                    report.files_installed += 1
                    report.bytes_downloaded += gained
                else:
                    report.files_failed += 1
                    report.failures.append((entry.path, err))

    if report.files_failed:
        return report

    # --- overrides ---
    with zipfile.ZipFile(mrpack) as zf:
        overrides = _override_members(zf, side)
        for rel, info in overrides.items():
            dest = target / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, dest.open("wb") as out:
                shutil.copyfileobj(src, out)
        report.overrides_extracted = len(overrides)

    # 只删除确认由上一版提供、磁盘内容仍匹配且新版不再提供的模组。
    if previous_mods:
        root = target.resolve()
        # 大小写不同也可能指向同一个文件（例如 macOS 的默认文件系统）。
        kept = {rel.as_posix().casefold() for rel in (*entries, *overrides)}
        for rel, (sha1, sha512) in sorted(previous_mods.items()):
            if rel.as_posix().casefold() in kept or not (sha1 or sha512):
                continue
            dest = target / rel
            if (not dest.is_symlink() and dest.resolve() == root / rel
                    and http._verify(dest, sha1, sha512, None)):
                dest.unlink()
                report.diff.removed.append(rel.as_posix())
    return report


def _relative_path(name: str) -> Path:
    relative = PureWindowsPath(name)
    if (relative.anchor or not relative.parts or ".." in relative.parts
            or any(":" in part for part in relative.parts)):
        raise ValueError(f"整合包内包含不安全的路径：{name!r}")
    return Path(*relative.parts)


def _entry_paths(index: Index, side: str) -> dict[Path, Entry]:
    entries = server_entries(index) if side == "server" else index.files
    return {_relative_path(entry.path): entry for entry in entries}


def _override_members(zf: zipfile.ZipFile, side: str) -> dict[Path, zipfile.ZipInfo]:
    prefixes = [OVERRIDES + "/"]
    if side == "server":
        prefixes.append(SERVER_OVERRIDES + "/")
    members: dict[Path, zipfile.ZipInfo] = {}
    for prefix in prefixes:
        for info in zf.infolist():
            if not info.is_dir() and info.filename.startswith(prefix):
                members[_relative_path(info.filename[len(prefix):])] = info
    return members


def _pack_cache_paths(file, cache_dir: Path) -> tuple[Path, Path]:
    filename = _relative_path(file.filename)
    if len(filename.parts) != 1:
        raise ValueError(f"无效的整合包文件名：{file.filename!r}")
    # 不同版本可能同名；新版下载成功后仍需保留旧包的清单以供重试。
    key = hashlib.sha256((file.sha512 or file.sha1 or file.url).encode("utf-8")).hexdigest()
    return cache_dir / "mrpack" / key / filename, cache_dir / filename


def cached_mods(file, cache_dir: Path) -> dict[Path, tuple[str | None, str | None]] | None:
    """从校验通过的旧版缓存获取模组清单；没有可靠的缓存就不清理。"""
    current, legacy = _pack_cache_paths(file, cache_dir)
    if not (file.sha1 or file.sha512):
        return None
    path = next((candidate for candidate in (current, legacy)
                 if http._verify(candidate, file.sha1, file.sha512, file.size or None)), None)
    if path is None:
        return None

    def in_mods(rel: Path) -> bool:
        return len(rel.parts) > 1 and rel.parts[0].lower() == "mods"

    mods = {
        rel: (entry.sha1, entry.sha512)
        for rel, entry in _entry_paths(read_index(path), "server").items()
        if in_mods(rel) and (entry.sha1 or entry.sha512)
    }
    with zipfile.ZipFile(path) as zf:
        for rel, info in _override_members(zf, "server").items():
            if in_mods(rel):
                digest = hashlib.sha512()
                with zf.open(info) as src:
                    for chunk in iter(lambda: src.read(1 << 20), b""):
                        digest.update(chunk)
                mods[rel] = (None, digest.hexdigest())
    return mods


def download_mrpack(
    file,
    dest_dir: Path,
    *,
    log: Callable[[str], None] = print,
) -> Path:
    """按内容标识缓存整合包，并复用能校验的旧版缓存。"""
    dest, legacy = _pack_cache_paths(file, dest_dir)
    candidates = (dest, legacy) if file.sha1 or file.sha512 else (dest,)
    for path in candidates:
        if http._verify(path, file.sha1, file.sha512, file.size or None):
            log(f"  整合包已在缓存中: {path.name}")
            return path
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
