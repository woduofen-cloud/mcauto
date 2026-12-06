"""各服务端加载器的安装与启动参数生成。

每个 ``install_*`` 都返回一个 :class:`Launcher`，它只知道怎么启动"它"，不关心内存和 JVM 参数（那些由 :meth:`Launcher.command` 统一拼）。
几个容易踩的坑，代码里已经处理：

* **Fabric** — ``meta.fabricmc.net/.../server/jar`` 必须带 installer 版本号，
  不带就 404（``/loader/1.21.1/0.20.1/server/jar`` → 404；``/loader/1.21.1/0.20.1/1.1.2/server/jar`` → 200）。
  而且这个 jar 只是引导器，首次运行还会去下原版服务端，所以这里干脆
  自己把原版 ``server.jar`` 也备好，并写 ``fabric-server-launcher.properties``。
* **Forge / NeoForge** — installer 会生成 ``libraries/.../unix_args.txt``
  （Linux）或 ``win_args.txt``（Windows），启动时要 ``java @unix_args.txt``，
  不是 ``-jar``。堆参数必须放在 ``@`` 之前。
* **Paper** — v2 API 已经下线（返回 410 Gone），现在只有
  ``fill.papermc.io/v3``，并且下载直链藏在 ``downloads["server:default"].url`` 里。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from . import crash, http, tuning
from .config import (
    FABRIC_META,
    FORGE_MAVENS,
    MOJANG_MANIFEST,
    NEOFORGE_MAVENS,
    PAPER_FILL,
    PURPUR_API,
)

# Aikar 风格的通用 G1 参数（Paper 会给出自己的一份，优先用它的）
DEFAULT_JVM_FLAGS = [
    "-XX:+UseG1GC",
    "-XX:+ParallelRefProcEnabled",
    "-XX:MaxGCPauseMillis=200",
    "-XX:+UnlockExperimentalVMOptions",
    "-XX:+DisableExplicitGC",
    "-XX:+AlwaysPreTouch",
    "-XX:G1NewSizePercent=30",
    "-XX:G1MaxNewSizePercent=40",
    "-XX:G1HeapRegionSize=8M",
    "-XX:G1ReservePercent=20",
    "-XX:G1HeapWastePercent=5",
    "-XX:G1MixedGCCountTarget=4",
    "-XX:InitiatingHeapOccupancyPercent=15",
    "-XX:G1MixedGCLiveThresholdPercent=90",
    "-XX:G1RSetUpdatingPauseTimePercent=5",
    "-XX:SurvivorRatio=32",
    "-XX:+PerfDisableSharedMem",
    "-XX:MaxTenuringThreshold=1",
    "-Dusing.aikars.flags=https://mcflags.emc.gs",
    "-Daikars.new.flags=true",
    # 崩溃现场留档：JVM 默认把 hs_err_pid*.log 写进"当前目录"，
    # 从别处启动就会在我们自己的工作目录里堆一堆垃圾（实测踩过 5 个）。
    # 这两条是相对路径，而启动时 cwd 一定是实例目录，所以日志会落在 <实例>/logs/ 下。
    "-XX:ErrorFile=logs/hs_err_pid%p.log",
    "-XX:+HeapDumpOnOutOfMemoryError",
    "-XX:HeapDumpPath=logs/",
]


_HEAP_FLAG_PREFIXES = ("-Xms", "-Xmx", "-XX:InitialHeapSize=", "-XX:MaxHeapSize=",
                        "-XX:SoftMaxHeapSize=", "-XX:MinHeapSize=")


def _is_heap_flag(flag: str) -> bool:
    """这条 JVM 参数是不是在指定堆大小（大小由 meta.memory 统一管）。"""
    return flag.startswith(_HEAP_FLAG_PREFIXES)


@dataclass
class Launcher:
    kind: str
    version: str
    args: list[str] = field(default_factory=list)
    jvm_flags: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def command(self, java: Path | str, memory: str, *, extra: list[str] | None = None,
                elastic: bool = False) -> list[str]:
        """拼 argv。堆统一写成 ``-Xms<MB>M`` / ``-Xmx<MB>M``。

        ``memory`` 是自由文本（CLI、面板、向导都让人手打），所以先规范化：
        JVM 认的裸数字单位是**字节**，把 ``5120`` 当 MB 写的人会得到一个 5 KB
        的堆，报错只有一行 ``Too small maximum heap``，完全看不出是单位问题。
        规范化失败会抛 :class:`crash.HeapError`，在起进程之前就把话说清楚。
        """
        heap = crash.normalize_memory(memory)
        # 堆内存只有一个真相（meta.memory）。用户/预设写在 jvm_flags 里的
        # -Xms/-Xmx/-XX:*HeapSize* 必须剥掉：留着就是两个 -Xms，JVM 取最后一个，
        # 把堆调小之后会变成 "Initial heap size set to a larger value than the
        # maximum heap size"，等于把一句配置错误翻译成了天书。
        flags = [f for f in (*self.jvm_flags, *(extra or [])) if not _is_heap_flag(f)]
        initial = heap
        if elastic:
            from .memory import elastic_xms

            initial = f"{elastic_xms(int(heap[:-1]))}M"
            overrides = ("-XX:MinHeapFreeRatio=", "-XX:MaxHeapFreeRatio=", "-XX:G1PeriodicGCInterval=")
            flags = [f for f in flags if not f.startswith(overrides) and f != "-XX:+AlwaysPreTouch"]
            flags += ["-XX:MinHeapFreeRatio=10", "-XX:MaxHeapFreeRatio=25", "-XX:G1PeriodicGCInterval=60000"]
        argv: list[str] = [
            str(java),
            f"-Xms{initial}",
            f"-Xmx{heap}",
            *flags,
            *self.args,
        ]
        return argv


def _args_file(directory: Path, installer_rel: str) -> Path | None:
    name = "win_args.txt" if os.name == "nt" else "unix_args.txt"
    path = directory / "libraries" / Path(installer_rel).parent / name
    return path if path.is_file() else None


def _run_installer(java: Path, installer: Path, server_dir: Path, *, log) -> str:
    cmd = [str(java), "-jar", str(installer), "--installServer", str(server_dir)]
    log(f"  运行安装器 {' '.join(cmd[:3])} …")
    proc = subprocess.run(
        cmd,
        cwd=str(server_dir),
        capture_output=True,
        text=True,
        errors="replace",
        timeout=1800,
    )
    tail = "\n".join((proc.stdout or "").strip().splitlines()[-12:] + (proc.stderr or "").strip().splitlines()[-12:])
    if proc.returncode != 0:
        raise RuntimeError(f"加载器安装器退出码 {proc.returncode}\n{tail}")
    return tail


# ---------------------------------------------------------------- Mojang 原版


def mojang_versions() -> list[dict]:
    data = http.get_json(MOJANG_MANIFEST, timeout=60)
    return list(data.get("versions") or [])


def mojang_version_json(mc_version: str) -> dict:
    for v in mojang_versions():
        if v.get("id") == mc_version:
            return http.get_json(v["url"], timeout=60)
    raise RuntimeError(f"Mojang 版本清单里找不到 Minecraft {mc_version}")


def install_vanilla(server_dir: Path, mc_version: str, *, log=print) -> Launcher:
    server_dir.mkdir(parents=True, exist_ok=True)
    meta = mojang_version_json(mc_version)
    dl = (meta.get("downloads") or {}).get("server")
    if not dl:
        raise RuntimeError(f"Minecraft {mc_version} 没有服务端下载（可能是仅客户端快照）")
    dest = server_dir / "server.jar"
    log(f"  下载原版服务端 server.jar（{dl.get('size', 0) / 1024 / 1024:.1f} MB）")
    http.download(
        dl["url"], dest, sha1=dl.get("sha1"), size=dl.get("size"),
        timeout=180, label="server.jar",
    )
    return Launcher(kind="vanilla", version=mc_version, args=["-jar", "server.jar", "nogui"])


# ---------------------------------------------------------------- Fabric


def fabric_installer_version() -> str:
    data = http.get_json(f"{FABRIC_META}/versions/installer", timeout=30)
    if not data:
        raise RuntimeError("拿不到 Fabric installer 版本列表")
    for item in data:
        if item.get("stable", True):
            return item["version"]
    return data[0]["version"]


def fabric_loader_versions(mc_version: str) -> list[str]:
    data = http.get_json(f"{FABRIC_META}/versions/loader/{mc_version}", timeout=30)
    return [x["loader"]["version"] for x in data]


def install_fabric(
    server_dir: Path,
    mc_version: str,
    loader_version: str | None = None,
    *,
    log=print,
) -> Launcher:
    server_dir.mkdir(parents=True, exist_ok=True)
    if not loader_version:
        available = fabric_loader_versions(mc_version)
        if not available:
            raise RuntimeError(f"Fabric 没有适配 Minecraft {mc_version} 的 loader")
        loader_version = available[0]
    installer = fabric_installer_version()
    url = f"{FABRIC_META}/versions/loader/{mc_version}/{loader_version}/{installer}/server/jar"
    launch_jar = server_dir / "fabric-server-launch.jar"
    log(f"  下载 Fabric 服务端启动器（loader {loader_version} / installer {installer}）")
    # 此端点没有校验和；直接用固定目标会把已有旧版当成缓存命中。
    with tempfile.TemporaryDirectory(prefix=".fabric-", dir=server_dir) as work:
        staged = Path(work) / launch_jar.name
        http.download(url, staged, timeout=180, label=launch_jar.name)
        staged.replace(launch_jar)

    # 顺手把原版服务端也备好，避免首次启动时才去下、卡在别人的超时上。
    vanilla_dir = server_dir
    try:
        meta = mojang_version_json(mc_version)
        dl = (meta.get("downloads") or {}).get("server") or {}
        if dl.get("url"):
            target = vanilla_dir / "server.jar"
            if not target.is_file():
                log("  预下载原版 server.jar …")
                http.download(
                    dl["url"], target, sha1=dl.get("sha1"), size=dl.get("size"),
                    timeout=180, label="server.jar",
                )
    except Exception as exc:  # noqa: BLE001 — 失败也让 fabric 启动器自己处理
        log(f"  [warn] 原版 server.jar 预下载失败（不影响，启动器会自己下）: {exc}")

    props = server_dir / "fabric-server-launcher.properties"
    if not props.is_file():
        props.write_text("serverJar=server.jar\n", encoding="utf-8")

    return Launcher(
        kind="fabric",
        version=loader_version,
        args=["-jar", "fabric-server-launch.jar", "nogui"],
        jvm_flags=tuning.default_jvm_flags(),
    )


# ---------------------------------------------------------------- Forge / NeoForge


def _maven_download(candidates: list[str], rel_path: str, dest: Path, *, log, label: str) -> Path:
    errors: list[str] = []
    for base in candidates:
        url = f"{base.rstrip('/')}/{rel_path}"
        try:
            log(f"  尝试 {base.split('//')[-1].split('/')[0]} …")
            return http.download(url, dest, timeout=180, retries=2, label=label)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{base}: {exc}")
    raise RuntimeError("所有镜像都失败:\n  " + "\n  ".join(errors))


def neoforge_artifact(mc_version: str, nf_version: str) -> tuple[str, str]:
    """返回 (maven 相对路径, 版本串)。
    1.20.1 的 NeoForge 还叫 ``net/neoforged/forge``，版本串带 MC 前缀；
    1.20.2 之后改成 ``net/neoforged/neoforge``，版本串就是 21.x.y 这种。
    """
    ver = (nf_version or "").strip()
    if mc_version and ver.startswith(mc_version + "-"):
        ver = ver[len(mc_version) + 1 :]
    if _mc_minor_at_most(mc_version, 20, 1):
        full = ver if ver.startswith("1.") else f"{mc_version}-{ver}"
        return f"net/neoforged/forge/{full}/forge-{full}-installer.jar", full
    return f"net/neoforged/neoforge/{ver}/neoforge-{ver}-installer.jar", ver
def _mc_minor_at_most(mc_version: str, major: int, minor: int) -> bool:
    nums = [int(n) for n in re.findall(r"\d+", mc_version or "")]
    if len(nums) >= 3:
        return (nums[1], nums[2]) <= (major, minor)
    if len(nums) == 2:
        return (nums[1], 0) <= (major, minor)
    return False
def install_neoforge(
    server_dir: Path,
    mc_version: str,
    nf_version: str,
    *,
    java: Path,
    log=print,
) -> Launcher:
    server_dir.mkdir(parents=True, exist_ok=True)
    rel, ver = neoforge_artifact(mc_version, nf_version)
    cache = Path(tempfile.gettempdir()) / f"mcauto-neoforge-{ver}.jar"
    installer = _maven_download(
        NEOFORGE_MAVENS, rel, cache, log=log, label=f"neoforge-{ver}-installer.jar"
    )
    _run_installer(java, installer, server_dir, log=log)

    args_file = _args_file(server_dir, rel)
    if args_file is None:
        raise RuntimeError(
            "NeoForge 安装器跑完了但没找到 unix_args.txt/win_args.txt。"
            "安装可能不完整（常见原因：maven.neoforged.net 不可达）"
        )
    rel_args = args_file.relative_to(server_dir).as_posix()
    return Launcher(
        kind="neoforge",
        version=ver,
        args=[f"@{rel_args}", "nogui"],
        jvm_flags=tuning.default_jvm_flags(),
        notes=[f"args 文件: {rel_args}"],
    )


def install_forge(
    server_dir: Path,
    mc_version: str,
    forge_version: str,
    *,
    java: Path,
    log=print,
) -> Launcher:
    server_dir.mkdir(parents=True, exist_ok=True)
    ver = forge_version.strip()
    full = ver if ver.startswith(f"{mc_version}-") else f"{mc_version}-{ver}"
    rel = f"net/minecraftforge/forge/{full}/forge-{full}-installer.jar"
    cache = Path(tempfile.gettempdir()) / f"mcauto-forge-{full}-installer.jar"
    installer = _maven_download(
        FORGE_MAVENS, rel, cache, log=log, label=f"forge-{full}-installer.jar"
    )
    _run_installer(java, installer, server_dir, log=log)

    args_file = _args_file(server_dir, rel)
    if args_file is None:
        raise RuntimeError("Forge 安装器跑完但没找到 unix_args.txt/win_args.txt")
    rel_args = args_file.relative_to(server_dir).as_posix()
    return Launcher(
        kind="forge",
        version=full,
        args=[f"@{rel_args}", "nogui"],
        jvm_flags=tuning.default_jvm_flags(),
        notes=[f"args 文件: {rel_args}"],
    )


# ---------------------------------------------------------------- Paper / Purpur


@dataclass
class PaperBuild:
    version: str
    build: int
    url: str
    filename: str
    sha256: str | None
    size: int
    jvm_flags: list[str] = field(default_factory=list)


def paper_versions() -> list[str]:
    data = http.get_json(f"{PAPER_FILL}/projects/paper/versions", timeout=60)
    out = []
    for entry in data.get("versions") or []:
        ver = entry.get("version") or {}
        if ver.get("id"):
            out.append(ver["id"])
    return out


def paper_latest_build(mc_version: str, *, channel: str = "STABLE") -> PaperBuild:
    builds = http.get_json(f"{PAPER_FILL}/projects/paper/versions/{mc_version}/builds", timeout=60)
    if not builds:
        raise RuntimeError(f"Paper 没有 Minecraft {mc_version} 的构建")
    ordered = sorted(builds, key=lambda b: int(b.get("id") or 0), reverse=True)
    chosen = None
    for b in ordered:
        if channel and (b.get("channel") or "STABLE").upper() != channel.upper():
            continue
        chosen = b
        break
    chosen = chosen or ordered[0]
    dl = (chosen.get("downloads") or {}).get("server:default") or {}
    if not dl.get("url"):
        raise RuntimeError(f"Paper {mc_version} build {chosen.get('id')} 没有 server:default 下载")
    return PaperBuild(
        version=mc_version,
        build=int(chosen.get("id") or 0),
        url=dl["url"],
        filename=dl.get("name") or f"paper-{mc_version}-{chosen.get('id')}.jar",
        sha256=(dl.get("checksums") or {}).get("sha256"),
        size=int(dl.get("size") or 0),
    )


def paper_recommended_flags(mc_version: str) -> list[str]:
    """PaperMC v3 会给出该版本推荐的 JVM 参数，直接拿来用.

    v3 的 /projects/paper/versions 返回的是 ``{"versions": {版本线: [版本]}}`` 这样的
    映射，单个版本的信息要去 ``/projects/paper/versions/{id}`` 取。
    """
    try:
        data = http.get_json(f"{PAPER_FILL}/projects/paper/versions/{mc_version}", timeout=60)
        ver = data.get("version") or {}
        flags = ((ver.get("java") or {}).get("flags") or {}).get("recommended") or []
        return [str(f) for f in flags] or tuning.default_jvm_flags()
    except Exception:  # noqa: BLE001
        return tuning.default_jvm_flags()


def install_paper(
    server_dir: Path,
    mc_version: str,
    *,
    channel: str = "STABLE",
    log=print,
) -> Launcher:
    server_dir.mkdir(parents=True, exist_ok=True)
    build = paper_latest_build(mc_version, channel=channel)
    dest = server_dir / "paper.jar"
    log(f"  下载 Paper {mc_version} build {build.build}（{build.size / 1024 / 1024:.1f} MB）")
    http.download(
        build.url, dest, sha512=None, size=build.size or None,
        timeout=180, label="paper.jar",
    )
    return Launcher(
        kind="paper",
        version=f"{mc_version}-{build.build}",
        args=["-jar", "paper.jar", "--nogui"],
        jvm_flags=paper_recommended_flags(mc_version),
    )


def purpur_versions() -> list[str]:
    data = http.get_json(f"{PURPUR_API}/purpur", timeout=60)
    return list((data.get("versions") or []))


def install_purpur(server_dir: Path, mc_version: str, *, log=print) -> Launcher:
    server_dir.mkdir(parents=True, exist_ok=True)
    info = http.get_json(f"{PURPUR_API}/purpur/{mc_version}/latest", timeout=60)
    build = info.get("build")
    dest = server_dir / "purpur.jar"
    url = f"{PURPUR_API}/purpur/{mc_version}/latest/download"
    log(f"  下载 Purpur {mc_version} build {build}")
    http.download(url, dest, timeout=180, label="purpur.jar")
    return Launcher(
        kind="purpur",
        version=f"{mc_version}-{build}",
        args=["-jar", "purpur.jar", "--nogui"],
        jvm_flags=tuning.default_jvm_flags(),
    )


# ---------------------------------------------------------------- 统一入口


def install_loader(
    kind: str,
    server_dir: Path,
    mc_version: str,
    loader_version: str | None,
    *,
    java: Path,
    log=print,
) -> Launcher:
    kind = (kind or "vanilla").lower()
    if kind == "fabric":
        return install_fabric(server_dir, mc_version, loader_version, log=log)
    if kind == "neoforge":
        if not loader_version:
            raise ValueError("NeoForge 需要 loader 版本（mrpack 里的 dependencies.neoforge）")
        return install_neoforge(server_dir, mc_version, loader_version, java=java, log=log)
    if kind == "forge":
        if not loader_version:
            raise ValueError("Forge 需要 loader 版本（mrpack 里的 dependencies.forge）")
        return install_forge(server_dir, mc_version, loader_version, java=java, log=log)
    if kind == "paper":
        return install_paper(server_dir, mc_version, log=log)
    if kind == "purpur":
        return install_purpur(server_dir, mc_version, log=log)
    if kind in ("vanilla", "quilt"):
        if kind == "quilt":
            raise RuntimeError("暂不支持 Quilt 服务端，可用 Fabric 替代")
        return install_vanilla(server_dir, mc_version, log=log)
    raise ValueError(f"未知加载器: {kind}")
