"""把"一个 Modrinth 整合包"变成"一台能跑的服务器".

这是整条流水线的编排层::

    选包 → 选版本 → 下 mrpack → 读 index 得 MC/加载器 → 选 Java
         → 装加载器 → 铺 mod + overrides → 写 eula/properties/meta

每一步都可能失败，而且失败点差异很大（CDN 超时 / 加载器 maven 不可达 /
Java 版本不对 / 包里是 Quilt），所以错误信息都带到命令输出里，不做静默降级。
"""

from __future__ import annotations

import shutil
import sys
import time
import zipfile
from pathlib import Path
from typing import Callable

from . import java as java_mod
from . import loaders, modrinth, mrpack, tuning
from .config import Settings, safe_name
from .manager import Instance, InstanceMeta, random_password


def _auto_memory(settings: Settings) -> str:
    """没指定内存时给多少：默认按本机硬件现算，关掉 auto_memory 才用配置里的值。"""
    if getattr(settings, "auto_memory", True):
        return tuning.heap_str()
    return settings.memory


def _progress_printer(prefix: str = "  ") -> Callable[[int, int], None]:
    state = {"last": 0.0, "last_pct": -1}
    is_tty = sys.stderr.isatty()

    def cb(done: int, total: int) -> None:
        if not is_tty:
            return
        now = time.monotonic()
        if now - state["last"] < 0.15:
            return
        state["last"] = now
        pct = int(done * 100 / total) if total else 0
        if pct == state["last_pct"]:
            return
        state["last_pct"] = pct
        bar = "#" * (pct // 4) + "." * (25 - pct // 4)
        sys.stderr.write(
            f"\r{prefix}[{bar}] {pct:3d}%  {done / 1048576:7.1f}/{total / 1048576:.1f} MB"
        )
        sys.stderr.flush()

    return cb


def resolve_target(
    pack: modrinth.Pack,
    *,
    version: str | None = None,
    mc: str | None = None,
    loader: str | None = None,
    allow_beta: bool = True,
) -> modrinth.Version:
    candidates = modrinth.versions(pack.slug or pack.id)
    if not candidates:
        raise RuntimeError(f"{pack.title} 没有任何可用版本")

    chosen = modrinth.pick_version(
        candidates, mc=mc, loader=loader, allow_beta=allow_beta, version_id=version
    )
    if chosen is None:
        tips = []
        if mc:
            tips.append(f"Minecraft {mc}")
        if loader:
            tips.append(f"加载器 {loader}")
        avail_mc = sorted({g for v in candidates[:60] for g in v.game_versions}, reverse=True)[:8]
        avail_ld = sorted({ld for v in candidates[:60] for ld in v.loaders})
        raise RuntimeError(
            f"{pack.title} 找不到匹配版本（{' + '.join(tips) or '任意'}）。\n"
            f"  可选 MC: {', '.join(avail_mc)}\n"
            f"  可选加载器: {', '.join(avail_ld)}\n"
            f"  提示: 去掉 --mc/--loader 让工具自己挑最新稳定版"
        )
    return chosen


def install_modpack(
    settings: Settings,
    slug: str,
    *,
    version: str | None = None,
    mc: str | None = None,
    loader: str | None = None,
    name: str | None = None,
    target_dir: Path | str | None = None,
    memory: str | None = None,
    port: int | None = None,
    workers: int | None = None,
    accept_eula: bool | None = None,
    install_java: bool = True,
    allow_beta: bool = True,
    dry_run: bool = False,
    log: Callable[[str], None] = print,
) -> Instance:
    settings.ensure()
    workers = workers or settings.download_workers

    log(f"[1/6] 查询整合包 {slug} …")
    pack = modrinth.project(slug)
    if not pack.server_ok:
        raise RuntimeError(
            f"{pack.title} 是纯客户端整合包（server_side={pack.server_side}），装不了服务端。\n"
            f"  这类包（例如 Fabulously Optimized）只包含客户端优化 mod。"
        )
    log(f"      {pack.title}  ·  下载 {pack.downloads:,}  ·  服务端 {pack.server_side}")

    log("[2/6] 选择版本 …")
    chosen = resolve_target(pack, version=version, mc=mc, loader=loader, allow_beta=allow_beta)
    log(f"      版本 {chosen.version_number}（{chosen.version_type}）  MC {', '.join(chosen.game_versions)}  "
        f"加载器 {', '.join(chosen.loaders)}")

    file = chosen.mrpack_file
    if file is None:
        raise RuntimeError(f"{chosen.version_number} 没有可下载的 .mrpack 文件")

    log("[3/6] 下载整合包 …")
    local_mrpack = mrpack.download_mrpack(file, settings.cache_dir, log=log)
    index = mrpack.read_index(local_mrpack)
    log(f"      包内: {index.name}  MC {index.minecraft}  {index.loader} {index.loader_version}")

    if not index.minecraft:
        raise RuntimeError("整合包 index 里没有 minecraft 版本，无法确定服务端版本")
    if index.loader == "quilt":
        raise RuntimeError(
            "这个整合包用 Quilt 加载器，暂不支持。可以找同名 Fabric 版本，或用 Quilt 官方 installer 手动装。"
        )

    need_java = java_mod.required_java(index.minecraft)
    log(f"[4/6] 准备 Java（需要正好 {need_java}）…")
    # exact=True：整合包里的 mod 常把 Java 主版本写成硬依赖（Cobblemon 就是
    # "depends java @ [21]"），装 27 会被加载器直接拒绝，所以这里要正好的版本。
    java_exe, java_ver = java_mod.require_java(
        settings, need_java, exact=True, auto_install=install_java, log=log
    )
    log(f"      使用 Java {java_ver}: {java_exe}")

    server_name = safe_name(name or pack.slug or pack.id)
    dest = Path(target_dir).expanduser().resolve() if target_dir else settings.server_dir(server_name)
    if dest.exists() and any(dest.iterdir()) and not (dest / "mcauto.json").exists():
        raise RuntimeError(f"目标目录 {dest} 已存在且非空，且不是 mcauto 实例。换个 --name 或 --dir")
    dest.mkdir(parents=True, exist_ok=True)

    if dry_run:
        log(f"[dry-run] 将安装到 {dest}")
        log(f"[dry-run] 服务端文件 {len(mrpack.server_entries(index))} 个，"
            f"客户端独有 {len(mrpack.client_only_entries(index))} 个会被跳过")
        raise SystemExit(0)

    log(f"[5/6] 安装加载器 {index.loader} …")
    launcher = loaders.install_loader(
        index.loader,
        dest,
        index.minecraft,
        index.loader_version,
        java=java_exe,
        log=log,
    )
    for note in launcher.notes:
        log(f"      {note}")

    log(f"[6/6] 铺 mod 与配置（{workers} 线程）…")
    report = mrpack.install_pack(
        local_mrpack,
        dest,
        side="server",
        workers=workers,
        progress=_progress_printer(),
        log=log,
    )
    if report.failures:
        log("      [warn] 以下文件下载失败（可在服务器启动前重跑 install 补下）:")
        for path, err in report.failures[:10]:
            log(f"        - {path}: {err}")
    log(f"      {report.summary()}")

    existing = (dest / "mcauto.json").is_file()
    if existing:
        instance = Instance.load(dest, settings)
        meta = instance.meta
    else:
        meta = InstanceMeta(name=server_name)
        instance = Instance.create(dest, meta, settings)

    meta.name = server_name
    meta.pack_slug = pack.slug
    meta.pack_title = pack.title
    meta.pack_version_id = chosen.id
    meta.pack_version_number = chosen.version_number
    meta.minecraft = index.minecraft
    meta.loader = launcher.kind
    meta.loader_version = launcher.version
    meta.java = str(java_exe)
    meta.memory = memory or _auto_memory(settings)
    meta.port = port or settings.server_port
    meta.rcon_port = meta.port + 10 if meta.port + 10 < 65535 else 25575
    if not meta.rcon_password:
        meta.rcon_password = random_password()
    meta.launcher = {
        "kind": launcher.kind,
        "version": launcher.version,
        "args": launcher.args,
        "jvm_flags": launcher.jvm_flags,
        "notes": launcher.notes,
    }
    instance.settings = settings
    instance.save()

    accept = settings.accept_eula if accept_eula is None else accept_eula
    if accept:
        meta.eula_accepted = True
        instance.save()
    instance.prepare_files(accept_eula=accept)
    if not accept:
        log("      注意: 还没同意 Minecraft EULA（eula.txt = false），启动前需要 `mcauto start --accept-eula`")

    log("")
    log(f"安装完成: {instance.path}")
    log(f"  mcauto start {meta.name} --accept-eula")
    return instance


def update_instance(
    settings: Settings,
    instance: Instance,
    *,
    version: str | None = None,
    workers: int | None = None,
    accept_eula: bool | None = None,
    force: bool = False,
    clean_removed: bool = True,
    log: Callable[[str], None] = print,
) -> mrpack.Diff:
    """把实例更新到整合包的另一个（默认最新）版本。"""
    meta = instance.meta
    if not meta.pack_slug:
        raise RuntimeError(f"{meta.name} 不是从整合包装的，无法用 update")
    if instance.running and not force:
        raise RuntimeError(f"{meta.name} 正在运行，先 stop 再 update（或加 --force）")

    workers = workers or settings.download_workers
    candidates = modrinth.versions(meta.pack_slug)

    target = None
    if version:
        target = modrinth.pick_version(candidates, version_id=version)
    else:
        target = modrinth.pick_version(candidates, mc=meta.minecraft, loader=meta.loader, allow_beta=True)
    if target is None:
        raise RuntimeError(f"找不到可更新的版本（version={version or '最新'}）")
    if target.id == meta.pack_version_id and not force:
        log(f"  已经是最新版本 {target.version_number}，无需更新")
        return mrpack.Diff()

    log(f"  更新 {meta.pack_version_number} → {target.version_number}")
    file = target.mrpack_file
    if file is None:
        raise RuntimeError("目标版本没有 .mrpack 文件")

    previous_mods = None
    if clean_removed and meta.pack_version_id != target.id:
        previous = next((v.mrpack_file for v in candidates if v.id == meta.pack_version_id), None)
        if previous is not None:
            try:
                previous_mods = mrpack.cached_mods(previous, settings.cache_dir)
            except (OSError, ValueError, RuntimeError, zipfile.BadZipFile) as exc:
                log(f"  [warn] 无法读取旧整合包清单：{exc}")
        if previous_mods is None:
            log("  · 未找到可校验的旧包缓存，保留现有模组")

    local = mrpack.download_mrpack(file, settings.cache_dir, log=log)
    index = mrpack.read_index(local)

    if index.minecraft != meta.minecraft:
        raise RuntimeError(
            f"MC 版本变了（{meta.minecraft} → {index.minecraft}），加载器和世界都要重建。\n"
            f"  建议新建实例: mcauto install {meta.pack_slug} --mc {index.minecraft} --name {meta.name}-{index.minecraft}"
        )
    if index.loader != meta.loader:
        raise RuntimeError(f"加载器变了（{meta.loader} → {index.loader}），请新建实例")

    expected_loader = index.loader_version
    if index.loader == "forge" and not expected_loader.startswith(f"{index.minecraft}-"):
        expected_loader = f"{index.minecraft}-{expected_loader}"
    elif index.loader == "neoforge":
        _, expected_loader = loaders.neoforge_artifact(index.minecraft, expected_loader)
    elif index.loader == "vanilla":
        expected_loader = index.minecraft

    launcher = None
    if force or meta.loader_version != expected_loader:
        log(f"  更新加载器 {meta.loader_version} → {expected_loader}")
        java_exe, _ = java_mod.require_java(
            settings, java_mod.required_java(index.minecraft), exact=True, log=log
        )
        launcher = loaders.install_loader(
            index.loader,
            instance.path,
            index.minecraft,
            index.loader_version,
            java=java_exe,
            log=log,
        )
    report = mrpack.install_pack(
        local,
        instance.path,
        side="server",
        workers=workers,
        progress=_progress_printer(),
        log=log,
        previous_mods=previous_mods,
    )
    log(f"    {report.summary()}")
    if report.files_failed:
        for path, err in report.failures[:10]:
            log(f"        - {path}: {err}")
        raise RuntimeError(f"更新未完成：{report.files_failed} 个文件下载失败，未更新版本记录。")
    log(f"  下载文件与模组清理差异: {report.diff.describe()}")
    if launcher is not None:
        meta.loader_version = launcher.version
        meta.launcher = {
            "kind": launcher.kind,
            "version": launcher.version,
            "args": launcher.args,
            "jvm_flags": launcher.jvm_flags,
            "notes": launcher.notes,
        }
        meta.java = str(java_exe)

    accept = settings.accept_eula if accept_eula is None else accept_eula
    if accept:
        meta.eula_accepted = True
    instance.prepare_files(accept_eula=accept)
    meta.pack_version_id = target.id
    meta.pack_version_number = target.version_number
    instance.save()
    log(f"  更新完成: {meta.name} → {target.version_number}")
    return report.diff


def install_vanilla_server(
    settings: Settings,
    mc_version: str,
    *,
    kind: str = "paper",
    name: str | None = None,
    target_dir: Path | str | None = None,
    memory: str | None = None,
    port: int | None = None,
    accept_eula: bool | None = None,
    install_java: bool = True,
    loader_version: str = "",
    log: Callable[[str], None] = print,
) -> Instance:
    """非整合包：直接装 Paper/Purpur/原版。"""
    settings.ensure()
    kind = (kind or "paper").lower()
    server_name = safe_name(name or f"{kind}-{mc_version}")
    dest = Path(target_dir).expanduser().resolve() if target_dir else settings.server_dir(server_name)
    if dest.exists() or dest.is_symlink():
        raise RuntimeError(f"目标目录已存在：{dest}。请换一个名称或目录；已有实例请使用更新入口。")
    need_java = java_mod.required_java(mc_version)
    log(f"[1/3] 准备 Java（需要 {need_java}+，{kind} {mc_version}）…")
    java_exe, java_ver = java_mod.require_java(
        settings, need_java, auto_install=install_java, log=log
    )
    log(f"      使用 Java {java_ver}: {java_exe}")
    dest.mkdir(parents=True, exist_ok=False)

    log(f"[2/3] 安装 {kind} {mc_version} …")
    launcher = loaders.install_loader(
        kind, dest, mc_version, loader_version or None, java=java_exe, log=log
    )

    meta = InstanceMeta(
        name=server_name,
        pack_slug="",
        pack_title=f"{kind} {mc_version}",
        pack_version_number=launcher.version,
        minecraft=mc_version,
        loader=launcher.kind,
        loader_version=launcher.version,
        java=str(java_exe),
        memory=memory or _auto_memory(settings),
        port=port or settings.server_port,
    )
    meta.rcon_port = meta.port + 10 if meta.port + 10 < 65535 else 25575
    meta.rcon_password = random_password()
    meta.launcher = {
        "kind": launcher.kind,
        "version": launcher.version,
        "args": launcher.args,
        "jvm_flags": launcher.jvm_flags,
        "notes": launcher.notes,
    }
    instance = Instance.create(dest, meta, settings)
    accept = settings.accept_eula if accept_eula is None else accept_eula
    if accept:
        meta.eula_accepted = True
        instance.save()
    instance.prepare_files(accept_eula=accept)

    log(f"[3/3] 完成: {dest}")
    log(f"  mcauto start {server_name} --accept-eula")
    return instance

def install_from_pack(
    settings: Settings,
    archive: Path,
    *,
    name: str | None = None,
    memory: str | None = None,
    port: int | None = None,
    with_worlds: bool = False,
    convert: bool = True,
    minecraft: str | None = None,
    loader: str | None = None,
    accept_eula: bool | None = None,
    install_java: bool = True,
    log: Callable[[str], None] = print,
) -> tuple[Instance, dict]:
    """从一个**上传的压缩包**装服务器。

    `convert=True` 时按「客户端整合包」处理：识别加载器/版本、剔除客户端专用 mod、
    把 config/kubejs/scripts/存档 搬进来；`convert=False` 时按「服务端包」处理：
    整包铺开，只补 EULA 与端口。
    """
    from . import convert as convert_mod

    settings.ensure()
    work = settings.data_dir / "uploads" / (archive.stem + "-unpacked")
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    log(f"[1/5] 解压 {archive.name} ...")
    root = convert_mod.extract(archive, work)

    plan = convert_mod.inspect(root)
    plan.minecraft = (minecraft or plan.minecraft or "").strip() or None
    plan.loader = (loader or plan.loader or "").strip().lower() or None
    log(f"      识别：{plan.kind} · {plan.loader or '-'} · MC {plan.minecraft or '-'}")
    plan.warnings = [w for w in plan.warnings if not (minecraft and w.startswith("没认出 MC"))
                     and not (loader and w.startswith("没认出 mod"))]
    if plan.client_mods:
        log(f"      客户端专用 mod {len(plan.client_mods)} 个会被剔除")
    for warn in plan.warnings:
        log(f"      ! {warn}")

    plan.minecraft = (minecraft or plan.minecraft or "").strip() or None
    plan.loader = (loader or plan.loader or "").strip().lower() or None
    if not plan.minecraft:
        raise ValueError("没认出 MC 版本，请在创建时手填（例如 1.21.1）")

    kind = (plan.loader or "paper").lower()
    if kind in ("quilt", ""):
        kind = "fabric" if plan.server_mods else "paper"
    if kind not in ("fabric", "forge", "neoforge", "paper", "purpur", "vanilla"):
        kind = "paper"

    log(f"[2/5] 装服务端 {kind} {plan.minecraft} ...")
    lv = (plan.loader_version or "").strip()
    if kind in ("forge", "neoforge") and (not lv or lv == plan.minecraft):
        for cand in (root / "libraries/net/neoforged/neoforge",
                     root / "libraries/net/minecraftforge/forge"):
            if cand.is_dir():
                vers = sorted((p.name for p in cand.iterdir() if p.is_dir()), reverse=True)
                if vers:
                    lv = vers[0]
                    break
    if kind in ("forge", "neoforge") and not lv:
        raise ValueError(
            f"这是 {kind} 服务端包，但包里的 libraries/ 没带 {kind} 版本号；"
            "请把版本填在创建页的「加载器版本」里（例如 21.1.80）"
        )
    inst = install_vanilla_server(
        settings, plan.minecraft, kind=kind, name=name, memory=memory,
        port=port, accept_eula=accept_eula, install_java=install_java,
        loader_version=lv, log=log,
    )

    log("[3/5] 铺文件 ...")
    if convert:
        stats = convert_mod.apply_plan(root, inst.path, plan, with_worlds=with_worlds)
    else:
        stats = _copy_pack_all(root, inst.path)
    log(f"      mod {stats.get('mods', 0)} 个，目录 {len(stats.get('dirs') or {})} 个")

    log("[4/5] 写元数据 ...")
    meta = inst.meta
    meta.pack_title = f"{plan.kind}: {(name or archive.stem)}"
    meta.pack_version_number = plan.loader_version or plan.minecraft
    meta.minecraft = plan.minecraft
    meta.launcher = dict(meta.launcher or {})
    meta.launcher.setdefault("notes", [])
    meta.launcher["notes"] = list(meta.launcher["notes"]) + plan.notes + [f"由 {archive.name} 转出"]
    report = plan.as_dict()
    report["applied"] = stats
    report["instance"] = getattr(inst.meta, "name", None) or inst.path.name
    (inst.path / "mcauto-convert.json").write_text(
        __import__("json").dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    inst.save()

    log("[5/5] 完成：" + str(inst.path))
    return inst, report


def _copy_pack_all(root: Path, dest: Path) -> dict:
    """服务端包：整包铺开，一个目录都不丢。

    整合包经常把自定义内容放在 `kubejs/`、`tacz/`、`trees/`、`runtime/` 这类不认识的目录里，
    跳过纯客户端缓存以及包装目录里未铺开的冲突文件。
    """
    from .convert import WRAPPER_DIRS

    skip = {"logs", "crash-reports", "screenshots"}
    skip |= {p.name.lower() for p in root.iterdir() if p.is_dir() and p.name.lower() in WRAPPER_DIRS}
    mods = 0
    dirs: dict[str, int] = {}
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if rel.parts and rel.parts[0].lower() in skip:
            continue
        target = dest / rel
        if target.exists():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        if rel.parts and rel.parts[0].lower() == "mods":
            mods += 1
        dirs[str(rel.parts[0]) if rel.parts else ""] = dirs.get(str(rel.parts[0]) if rel.parts else "", 0) + 1
    return {"mods": mods, "dirs": dirs}
