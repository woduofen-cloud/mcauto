"""存档备份：打包、轮转、还原.

几个关键取舍，都是被真实事故educate出来的：

* **热备必须 save-off**。服务器运行时直接 zip 世界目录，region 文件可能正在
  被写（Minecraft 的 Anvil 格式分区块落盘），压出来的是"半个区块"，还原之后
  就是地形上一个空洞或者一坨错乱方块——比没备份更糟。所以运行中备份先
  ``save-off`` 停掉自动存盘、``save-all flush`` 把内存刷干净，压完再 ``save-on``，
  并且用 ``try/finally`` 保证压失败也会把存盘重新打开。
* **``session.lock`` 不备**。那个文件是 Java 用来防多实例同时写世界的，
  在 Windows 上通常被独占打开，读它会抛 ``PermissionError``；而且它本来就不该
  被还原（还原旧 lock 会让服务器认为世界被占用）。
* **备份完就做原子替换**。先写 ``.zip.part``，成功再改名，中途断电/崩溃不会
  留下一个"看起来存在、其实打不开"的 zip。
* **还原前先自动备一份**。手滑还原错版本是这类功能最常见的翻车方式。
"""

from __future__ import annotations

import os
import shutil
import tempfile
import time
import zipfile
import zlib
from datetime import datetime
from pathlib import Path, PureWindowsPath

from .policy import DEFAULT_BACKUP_GLOBS, Policy

BACKUP_DIR = "backups"
_RESTORE_PREFIX = ".mcauto-restore-"
SKIP_NAMES = {"session.lock"}
# 这些目录在备份里没有意义：日志能删、缓存会重建，塞进来只是让 zip 变大
SKIP_DIRS = {"logs", "backups", "crash-reports", "cache", ".cache", "libraries", "versions"}


def backup_dir(inst_path: Path) -> Path:
    return inst_path / BACKUP_DIR


def _walk_globs(root: Path, globs: tuple[str, ...]) -> list[Path]:
    """按 glob 收集文件，去重并保持稳定顺序。

    ``world`` 这种 glob 命中的是**目录**，必须整棵走进去收文件——早先版本只收
    ``is_file()`` 的命中项，结果每次备份都只有 server.properties 那几个小文件，
    世界一个字节都没进去（一份 1.6 KB 的"备份"，还原时才发现）。
    """
    seen: set[Path] = set()

    def take(path: Path) -> None:
        if path.name in SKIP_NAMES:
            return
        rel_parts = path.relative_to(root).parts
        if rel_parts and (rel_parts[0] in SKIP_DIRS or rel_parts[0].startswith(_RESTORE_PREFIX)):
            return
        seen.add(path)

    for pattern in globs:
        try:
            matches = list(root.glob(pattern))
        except (OSError, ValueError):
            continue
        for path in matches:
            if path.is_file():
                take(path)
                continue
            if not path.is_dir() or path.name in SKIP_DIRS:
                continue
            try:
                for child in path.rglob("*"):
                    if child.is_file():
                        take(child)
            except OSError:
                continue
    return sorted(seen, key=lambda p: p.relative_to(root).as_posix())


def _human(size: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024.0  # type: ignore[assignment]
    return f"{size:.1f} GB"


def create(
    inst,
    *,
    policy: Policy | None = None,
    log=print,
    reason: str = "manual",
    announce: bool = True,
    strict: bool = False,
) -> Path | None:
    """给一个实例打一份备份，返回 zip 路径。

    ``inst`` 只要有 ``path`` / ``running`` / ``send`` 这几样就够（故意不做类型标注，
    免得 manager 和 backup 互相 import 成环）。
    """
    pol = policy or Policy()
    root: Path = inst.path
    out_dir = backup_dir(root)
    out_dir.mkdir(parents=True, exist_ok=True)

    files = _walk_globs(root, pol.globs)
    if not files:
        log(f"  [warn] {root.name} 里没找到要备份的东西（世界还没生成？）")
        return None

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = out_dir / f"{root.name}-{stamp}.zip"
    # 同一秒内点两次"立即备份"不能互相覆盖
    dup = 1
    while target.exists():
        dup += 1
        target = out_dir / f"{root.name}-{stamp}-{dup}.zip"
    tmp = target.with_suffix(".zip.part")

    total = 0
    for path in files:
        try:
            total += path.stat().st_size
        except OSError:
            pass

    log(f"  备份 {root.name}：{len(files)} 个文件，约 {_human(total)}（{reason}）")

    hot = bool(getattr(inst, "running", False)) and pol.backup_while_running
    saving_off = False
    warnings: list[str] = []
    try:
        if hot:
            inst.send("save-off")
            saving_off = True
            inst.send("save-all flush")
            log("  · 已暂停自动存盘并 flush，开始打包")
            time.sleep(1.5)  # 等最后一个 flush 真正落盘
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            # 备注里记下这次备份是谁触发的：文件名里塞中文会惹麻烦，
            # zip 备注是标准字段，资源管理器/7z 都能看到
            zf.comment = f"{root.name} · {reason} · {stamp}".encode("utf-8")
            for index, path in enumerate(files, 1):
                arcname = path.relative_to(root).as_posix()
                try:
                    zf.write(path, arcname)
                except (OSError, PermissionError) as exc:
                    if strict:
                        raise
                    # 单个文件读不了（正被独占）不该让整份备份报废，
                    # 但要记下来，还原前用户有权知道少了什么
                    warnings.append(f"{arcname}: {exc}")
                if index % 500 == 0:
                    log(f"  · 已打包 {index}/{len(files)}")
        os.replace(tmp, target)
    except BaseException:
        # 任何中断都别留下半个 zip，也不想留下一个悬挂的 .part
        tmp.unlink(missing_ok=True)
        raise
    finally:
        if saving_off:
            try:
                inst.send("save-on")
                log("  · 已恢复自动存盘")
            except Exception as exc:  # noqa: BLE001
                log(
                    f"  [ERROR] save-on 失败（{exc}）！服务器现在不会自动存盘，"
                    "请手动在控制台执行 save-on"
                )

    size = target.stat().st_size if target.exists() else 0
    ratio = f"，压缩到 {size / total:.0%}" if total else ""
    log(f"  ✓ {target.name}（{_human(size)}{ratio}）")
    if warnings:
        log(f"  [warn] {len(warnings)} 个文件没备进去：")
        for line in warnings[:5]:
            log(f"        {line}")
        if len(warnings) > 5:
            log(f"        …还有 {len(warnings) - 5} 个")

    prune(out_dir, pol.backup_keep, log=log)
    return target


def prune(out_dir: Path, keep: int, *, log=print) -> list[str]:
    """只保留最新 ``keep`` 份。返回被删的文件名。"""
    if keep <= 0:
        return []
    zips = sorted(
        (p for p in out_dir.glob("*.zip") if p.is_file()),
        key=lambda p: (p.stat().st_mtime, p.name),
    )
    removed: list[str] = []
    for old in zips[:-keep] if len(zips) > keep else []:
        try:
            old.unlink()
            removed.append(old.name)
        except OSError:
            continue
    if removed:
        log(f"  · 清理旧备份 {len(removed)} 份")
    return removed


def _zip_reason(path: Path) -> str:
    """读 zip 备注里的触发原因；老备份没有备注就如实说不知道。"""
    try:
        with zipfile.ZipFile(path) as zf:
            comment = zf.comment.decode("utf-8", "replace").strip()
    except (OSError, zipfile.BadZipFile):
        return ""
    parts = [p.strip() for p in comment.split("·")]
    return parts[1] if len(parts) >= 2 else ""


def list_backups(inst_path: Path) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    folder = backup_dir(inst_path)
    if not folder.is_dir():
        return out
    for path in sorted(folder.glob("*.zip"), key=lambda p: p.name, reverse=True):
        try:
            st = path.stat()
        except OSError:
            continue
        out.append(
            {
                "name": path.name,
                "size": st.st_size,
                "mtime": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
                "reason": _zip_reason(path),
            }
        )
    return out


def _restore_targets(zf: zipfile.ZipFile, root: Path) -> list[tuple[zipfile.ZipInfo, Path]]:
    """先校验所有条目，避免在发现不安全路径前就覆盖存档。"""
    targets: list[tuple[zipfile.ZipInfo, Path]] = []
    for info in zf.infolist():
        name = info.filename.replace("\\", "/")
        relative = PureWindowsPath(name)
        if (relative.anchor or not relative.parts or ".." in relative.parts
                or any(":" in part for part in relative.parts)):
            raise ValueError(f"备份内包含不安全的路径：{info.filename!r}")
        dest = (root / name).resolve()
        if dest == root or not dest.is_relative_to(root):
            raise ValueError(f"备份内的路径不在实例目录内：{info.filename!r}")
        if dest.relative_to(root).parts[0].startswith(_RESTORE_PREFIX):
            raise ValueError(f"备份内包含还原临时目录：{info.filename!r}")
        targets.append((info, dest))
    return targets


class _RestoreRollbackError(RuntimeError):
    pass


def _apply_restore(root: Path, staged: Path, originals: Path) -> None:
    """已完整解压；替换文件失败时还原原文件，移除本次新增项。"""
    applied: list[tuple[Path, Path | None]] = []
    new_dirs: list[Path] = []
    try:
        for src in sorted(staged.rglob("*")):
            rel = src.relative_to(staged)
            dest = root / rel
            if src.is_dir():
                if not dest.is_dir():
                    dest.mkdir()
                    new_dirs.append(dest)
                continue

            original = None
            if dest.exists():
                if not dest.is_file():
                    raise IsADirectoryError(str(dest))
                original = originals / rel
                original.parent.mkdir(parents=True, exist_ok=True)
                if os.name != "nt":
                    shutil.copymode(dest, src)
            applied.append((dest, original))
            if original is not None:
                os.replace(dest, original)
            os.replace(src, dest)
    except BaseException:
        failures = []
        for dest, original in reversed(applied):
            try:
                if original is None:
                    dest.unlink(missing_ok=True)
                elif original.exists():
                    os.replace(original, dest)
            except OSError as exc:
                failures.append(str(exc))
        for directory in reversed(new_dirs):
            try:
                directory.rmdir()
            except OSError as exc:
                failures.append(str(exc))
        if failures:
            raise _RestoreRollbackError(
                f"还原失败且未完全回滚；恢复文件保留在 {originals.parent}：{'; '.join(failures)}"
            )
        raise


def restore(
    inst,
    name: str,
    *,
    log=print,
    safety: bool = True,
) -> Path | None:
    """把某份备份解回实例目录。

    要求实例已停止——运行中还原会让服务器把内存里的世界再写回去，覆盖掉刚解出的
    数据，等于白干。
    """
    root = Path(inst.path).resolve()
    folder = backup_dir(root)
    # 只允许 basename：用户传 ../../etc/passwd 也不能越出 backups 目录
    safe_name = Path(name).name
    archive = folder / safe_name
    if not archive.is_file():
        raise FileNotFoundError(f"没有这份备份：{archive}")
    if getattr(inst, "running", False):
        raise RuntimeError("服务器还在运行，先 stop 再还原")

    work = None
    keep_work = False
    try:
        work = Path(tempfile.mkdtemp(prefix=_RESTORE_PREFIX, dir=root))
        staged = work / "staged"
        staged.mkdir()
        restored = 0
        try:
            with zipfile.ZipFile(archive) as zf:
                for info, dest in _restore_targets(zf, root):
                    src = staged / dest.relative_to(root)
                    if info.is_dir():
                        src.mkdir(parents=True, exist_ok=True)
                        continue
                    src.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info) as entry, src.open("xb") as out:
                        shutil.copyfileobj(entry, out)
                    restored += 1
        except (zipfile.BadZipFile, EOFError, RuntimeError, zlib.error) as exc:
            raise ValueError(f"无法解压备份 {safe_name}：{exc}") from exc
        if safety:
            try:
                pol = Policy.from_dict(getattr(getattr(inst, "meta", None), "policy", None))
                pol.backup_while_running = False
                pol.backup_keep = 0
                made = create(inst, policy=pol, log=log, reason="还原前快照", strict=True)
            except Exception as exc:
                raise RuntimeError(f"还原前快照失败，已取消还原：{exc}") from exc
            if made:
                log(f"  · 还原前快照：{made.name}")

        if getattr(inst, "running", False):
            raise RuntimeError("服务器还在运行，先 stop 再还原")
        _apply_restore(root, staged, work / "originals")
    except _RestoreRollbackError:
        keep_work = True
        raise
    except OSError as exc:
        raise RuntimeError(f"还原失败：{exc}") from exc
    finally:
        if work is not None and not keep_work:
            shutil.rmtree(work, ignore_errors=True)
    log(f"  ✓ 已还原 {restored} 个文件 ← {safe_name}")
    return archive


def default_globs() -> tuple[str, ...]:
    return DEFAULT_BACKUP_GLOBS
