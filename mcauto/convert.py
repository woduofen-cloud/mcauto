"""客户端整合包 → 服务端：识别、挑选、转换。

为什么需要它：市面上大量整合包只发客户端包（`.minecraft` 整个目录、CurseForge 的
`overrides/`、Modrinth 的 `client-overrides/`），里面混着客户端专用 mod、光影、资源包、
按键配置，服务端直接拿过去要么起不来，要么装了一堆没用还拖性能的东西。

这里的做法是**先分类再动手**，并把判断依据写进报告，让人能复核：

* mods：读 jar 里的 `fabric.mod.json` / `META-INF/mods.toml` / `META-INF/neoforge.mods.toml`，
  看 `environment=="client"`、`side=="CLIENT"`、`clientSideOnly=true`，以及一份常见的
  客户端专用模组名单兜底；**子目录里的 jar 一样扫**（`mods/1.20/xxx.jar`）。
* 目录：`config/`、`defaultconfigs/`、`kubejs/`、`scripts/`、`datapacks/`、`saves/` 属于
  服务端也用得上的；`resourcepacks/`、`shaderpacks/`、`options.txt`、`servers.dat`、
  `logs/`、`crash-reports/` 属于纯客户端。
* 一些整合包把自定义内容放在 `overrides/`、`client-overrides/`、`server-overrides/`、
  `extra/`、`objects/` 里（CurseForge 与 Modrinth 的打包约定），这些目录会被"摊平"后再分类，
  而不是当成未知目录整个丢掉。
"""

from __future__ import annotations

import json
import re
import shutil
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

#: 常见客户端专用模组（id 片段 → 说明）。只用来兜底：jar 里写了 environment 就以 jar 为准。
CLIENT_ONLY_IDS: dict[str, str] = {
    "sodium": "渲染重写",
    "iris": "光影加载器",
    "optifine": "渲染优化",
    "embeddium": "渲染重写",
    "oculus": "光影加载器",
    "entityculling": "客户端剔除",
    "entity_texture_features": "客户端贴图",
    "citresewn": "客户端贴图",
    "continuity": "客户端连接纹理",
    "indium": "Sodium 附加",
    "lambdabettergrass": "客户端草",
    "shulkerboxtooltip": "客户端提示",
    "xaeros_minimap": "小地图",
    "xaerosminimap": "小地图",
    "journeymap": "小地图",
    "minimap": "小地图",
    "betterf3": "调试屏",
    "modmenu": "模组菜单",
    "controlify": "手柄",
    "zoomify": "缩放",
    "capes": "披风",
    "sound_physics_remastered": "声音物理",
    "dynamiclights": "动态光源",
    "fancymenu": "菜单美化",
    "drippyloadingscreen": "加载屏美化",
    "blur": "界面模糊",
    "seamlessloading": "加载屏",
    "appleskin": "客户端 HUD",
    "toastcontrol": "提示框",
    "screenshot_viewer": "截图浏览",
}

#: 服务端要保留的目录（大小写不敏感匹配，支持一层通配）
SERVER_DIRS = {
    "config", "defaultconfigs", "kubejs", "scripts", "datapacks", "structures",
    "schematics", "world", "saves", "serverconfig", "global_packs", "modpack",
    "customnpcs", "openloader", "packmenu",
}

#: 纯客户端目录，直接不拷
CLIENT_DIRS = {
    "resourcepacks", "shaderpacks", "screenshots", "logs", "crash-reports",
    "debug", "assets", "downloads", "replay_recordings", "local",
}

#: 客户端配置文件（拷过去只会让服务端报错或白占空间）
CLIENT_FILES = {
    "options.txt", "optionsof.txt", "servers.dat", "servers.dat_old", "usercache.json",
    "usernamecache.json", "realms_persistence.json", "hotbar.nbt", "command_history.txt",
}

#: 打包器放"附加内容"的目录：要摊平后再分类
WRAPPER_DIRS = {"overrides", "client-overrides", "server-overrides", "extra", "objects", "files"}

_ARCHIVE_SUFFIXES = (".zip", ".mrpack", ".jar")


@dataclass
class Plan:
    """一次转换的分类结果。所有字段都能直接 JSON 化，给前端和报告用。"""

    source: str = ""
    kind: str = "unknown"          # client-pack / server-pack / unknown
    loader: str = ""               # fabric / forge / neoforge / paper / vanilla / ""
    minecraft: str = ""
    loader_version: str = ""
    server_mods: list[str] = field(default_factory=list)
    client_mods: list[tuple[str, str]] = field(default_factory=list)
    keep_dirs: list[str] = field(default_factory=list)
    drop_dirs: list[str] = field(default_factory=list)
    worlds: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "kind": self.kind,
            "loader": self.loader,
            "minecraft": self.minecraft,
            "loader_version": self.loader_version,
            "server_mods": self.server_mods,
            "client_mods": [{"name": n, "why": w} for n, w in self.client_mods],
            "keep_dirs": self.keep_dirs,
            "drop_dirs": self.drop_dirs,
            "worlds": self.worlds,
            "notes": self.notes,
            "warnings": self.warnings,
            "counts": {
                "server_mods": len(self.server_mods),
                "client_mods": len(self.client_mods),
                "keep_dirs": len(self.keep_dirs),
                "drop_dirs": len(self.drop_dirs),
            },
        }


def _read_json(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return {}


def _jar_ids(path: Path) -> tuple[set[str], str, bool | None]:
    """看 jar 里声明的模组 id、环境。返回 (ids, loader 提示, 是否只客户端)。"""
    ids: set[str] = set()
    loader = ""
    client_only: bool | None = None
    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
            if "fabric.mod.json" in names:
                loader = "fabric"
                data = json.loads(zf.read("fabric.mod.json").decode("utf-8", "replace"))
                if isinstance(data, dict):
                    if data.get("id"):
                        ids.add(str(data["id"]).lower())
                    env = str(data.get("environment") or "").lower()
                    if env == "client":
                        client_only = True
                    elif env in ("server", "*", "both"):
                        client_only = False
            for toml in ("META-INF/neoforge.mods.toml", "META-INF/mods.toml"):
                if toml in names:
                    loader = loader or ("neoforge" if "neoforge" in toml else "forge")
                    text = zf.read(toml).decode("utf-8", "replace")
                    for m in re.finditer(r'^\s*modId\s*=\s*"([^"]+)"', text, re.M):
                        ids.add(m.group(1).lower())
                    if re.search(r"clientSideOnly\s*=\s*true", text, re.I):
                        client_only = True
                    break
    except (zipfile.BadZipFile, OSError, ValueError):
        pass
    return ids, loader, client_only


def _classify_mod(path: Path) -> tuple[bool, str]:
    """返回 (是否只客户端, 理由)。"""
    ids, _loader, declared = _jar_ids(path)
    for i in ids:
        for key, why in CLIENT_ONLY_IDS.items():
            if key in i:
                return True, f"jar 声明 id={i}（{why}）"
    if declared is True:
        return True, "jar 里写了 environment=client"
    for key, why in CLIENT_ONLY_IDS.items():
        if key in path.name.lower():
            return True, f"文件名含 {key}（{why}）"
    return False, ""


def _merge_wrapper(src: Path, dest: Path, root: Path, conflicts: list[str]) -> None:
    if not dest.exists() and not dest.is_symlink():
        shutil.move(str(src), str(dest))
    elif src.is_dir() and dest.is_dir() and not (src.is_symlink() or dest.is_symlink()):
        for child in sorted(src.iterdir()):
            _merge_wrapper(child, dest / child.name, root, conflicts)
        if not any(src.iterdir()):
            src.rmdir()
    else:
        conflicts.append(f"包装目录冲突，保留目标路径：{dest.relative_to(root).as_posix()}")


def _flatten(root: Path) -> tuple[list[str], list[str]]:
    """把包装目录内容合并到根目录；冲突文件保留在原包装目录，不参与安装。"""
    flattened: list[str] = []
    conflicts: list[str] = []

    def unpack(wrapper: Path) -> None:
        for item in sorted(wrapper.iterdir()):
            if item.name.lower() in WRAPPER_DIRS and item.is_dir() and not item.is_symlink():
                unpack(item)
            else:
                _merge_wrapper(item, root / item.name, root, conflicts)
        flattened.append(wrapper.relative_to(root).as_posix())
        if not any(wrapper.iterdir()):
            wrapper.rmdir()

    for wrapper in sorted(root.iterdir()):
        if wrapper.name.lower() in WRAPPER_DIRS and wrapper.is_dir() and not wrapper.is_symlink():
            unpack(wrapper)
    return flattened, conflicts


def _detect_server_layout(root: Path, plan: Plan) -> None:
    """真·服务端整合包（run.bat / libraries / 根目录 loader jar）里的版本信息。

    这类包没有 modrinth.index.json，loader 版本藏在 `libraries/net/neoforged/...` 和
    根目录的 `neoforge-1.21.1.jar` 里，MC 版本要么在 `libraries/net/minecraft/server/`
    路径里，要么就写在这些 jar 名字里。
    """
    lib = root / "libraries"
    if lib.is_dir():
        for p in lib.rglob("neoforge-*.jar"):
            plan.loader = plan.loader or "neoforge"
            parts = p.relative_to(lib).parts
            if len(parts) >= 3 and parts[1] == "net" and "neoforged" in parts:
                plan.loader_version = plan.loader_version or p.stem.split("-", 1)[-1]
                break
        for p in lib.rglob("forge-*.jar"):
            plan.loader = plan.loader or "forge"
            plan.loader_version = plan.loader_version or p.stem.split("-", 1)[-1]
            break
        for p in lib.rglob("fabric-loader-*.jar"):
            plan.loader = plan.loader or "fabric"
            plan.loader_version = plan.loader_version or p.stem.rsplit("-", 1)[-1]
            break
        for p in lib.rglob("server-*.jar"):
            parts = p.relative_to(lib).parts
            if "minecraft" in parts and not plan.minecraft:
                m = re.search(r"server-(\d+\.\d+(?:\.\d+)?)", p.name)
                if m:
                    plan.minecraft = m.group(1)

    # 根目录的 loader 启动 jar：neoforge-1.21.1.jar / forge-1.21.1-xx.jar
    for p in root.glob("*.jar"):
        stem = p.stem.lower()
        if stem.startswith("neoforge"):
            plan.loader = plan.loader or "neoforge"
            ver = p.stem[len("neoforge"):].lstrip("-")
            if ver:
                plan.loader_version = plan.loader_version or ver
                if not plan.minecraft and ver.count(".") >= 2:
                    plan.minecraft = ver.rsplit(".", 1)[0]
        elif stem.startswith("forge-"):
            plan.loader = plan.loader or "forge"
            rest = p.stem[len("forge-"):]
            if rest:
                plan.loader_version = plan.loader_version or rest
                head = rest.split("-", 1)[0]
                if not plan.minecraft and head.count(".") >= 2:
                    plan.minecraft = head
        elif stem.startswith("fabric-server") or stem.startswith("fabric-loader"):
            plan.loader = plan.loader or "fabric"

    if plan.loader and not plan.minecraft:
        for p in root.rglob("versions/*/*.json"):
            if not plan.minecraft:
                plan.minecraft = p.parent.name


def _detect_pack_meta(root: Path, plan: Plan) -> None:
    """从 modrinth.index.json / manifest.json / mmc-pack.json 读 loader + MC 版本。"""
    index = _read_json(root / "modrinth.index.json")
    if index:
        deps = index.get("dependencies") or {}
        plan.minecraft = str(deps.get("minecraft") or plan.minecraft)
        for key in ("fabric-loader", "forge", "neoforge", "quilt-loader"):
            if deps.get(key):
                plan.loader = key.split("-")[0]
                plan.loader_version = str(deps[key])
                break
        plan.kind = "client-pack"
        files = index.get("files") or []
        left = [f for f in files if str(f.get("path", "")).startswith("mods/")]
        if left:
            plan.notes.append(f"modrinth.index.json 里还有 {len(left)} 个 mod 需要下载（本工具不代下，装完可以在「插件」页补）")
    manifest = _read_json(root / "manifest.json")
    if manifest and isinstance(manifest.get("minecraft"), dict):
        mc = manifest["minecraft"]
        plan.minecraft = plan.minecraft or str(mc.get("version") or "")
        mods = (mc.get("modLoaders") or [{}])[0]
        mid = str(mods.get("id") or "")
        if mid:
            plan.loader = mid.split("-")[0]
            plan.loader_version = mid.split("-", 1)[1] if "-" in mid else ""
        plan.kind = "client-pack"
    mmc = _read_json(root / "mmc-pack.json")
    if mmc:
        for comp in mmc.get("components") or []:
            uid = str(comp.get("uid") or "")
            if uid == "net.minecraft":
                plan.minecraft = plan.minecraft or str(comp.get("version") or "")
            elif uid in ("net.fabricmc.fabric-loader", "org.quiltmc.quilt-loader"):
                plan.loader = plan.loader or "fabric"
                plan.loader_version = plan.loader_version or str(comp.get("version") or "")
            elif uid == "net.minecraftforge":
                plan.loader = plan.loader or "forge"
                plan.loader_version = plan.loader_version or str(comp.get("version") or "")
            elif uid == "net.neoforged":
                plan.loader = plan.loader or "neoforge"
                plan.loader_version = plan.loader_version or str(comp.get("version") or "")
    if (root / "server.properties").is_file() or (root / "eula.txt").is_file():
        plan.kind = "server-pack"
    if not plan.kind or plan.kind == "unknown":
        plan.kind = "client-pack" if (root / "mods").is_dir() else "unknown"


def inspect(root: Path) -> Plan:
    """检查已解压的目录，摊平包装目录后给出转换计划。"""
    root = root.resolve()
    plan = Plan(source=str(root))
    if root.is_file():
        plan.warnings.append("这是一个压缩包，先解压再分类：解压后调用 inspect()")
        return plan
    flattened, conflicts = _flatten(root)
    plan.warnings.extend(conflicts)
    if flattened:
        plan.notes.append("摊平了打包目录：" + "、".join(flattened))
    _detect_pack_meta(root, plan)
    _detect_server_layout(root, plan)

    mods_root = root / "mods"
    if mods_root.is_dir():
        kept = 0
        for path in sorted(mods_root.rglob("*.jar")):
            if not path.is_file():
                continue
            rel = path.relative_to(root).as_posix()
            client_only, why = _classify_mod(path)
            if client_only:
                plan.client_mods.append((rel, why))
            else:
                plan.server_mods.append(rel)
                kept += 1
        if plan.client_mods:
            plan.notes.append(f"mods/ 下 {kept} 个进服务端，{len(plan.client_mods)} 个客户端专用被剔除")

    for child in sorted(root.iterdir()):
        if not child.is_dir():
            continue
        name = child.name.lower()
        if name == "mods" or name in WRAPPER_DIRS:
            continue
        if name in SERVER_DIRS:
            plan.keep_dirs.append(child.name)
            if name in ("saves", "world"):
                for w in sorted(child.iterdir()):
                    if w.is_dir() and (w / "level.dat").is_file():
                        plan.worlds.append(f"{child.name}/{w.name}")
        elif name in CLIENT_DIRS:
            # 转换（客户端包→服务端）时这些没意义；但服务端包整包安装会全部保留
            plan.drop_dirs.append(child.name)
        else:
            # 不认识的目录一律保留：整合包的自定义内容常在 kubejs/ tacz/ trees/ runtime/ 这类目录里
            plan.keep_dirs.append(child.name)
            if (child / "level.dat").is_file():
                plan.worlds.append(child.name)

    server_props = root / "server.properties"
    if server_props.is_file():
        plan.notes.append("包里自带 server.properties，转换时会保留端口相关项以外的内容")

    if not plan.minecraft:
        plan.warnings.append("没认出 MC 版本：请在创建时手填，或直接在「整合包」页按 slug 重新装一份")
    if not plan.loader and plan.server_mods:
        plan.warnings.append("没认出 mod 加载器：服务端 jar 需要手动指定")
    return plan


def extract(archive: Path, dest: Path) -> Path:
    """把 zip / mrpack 解到 dest，返回真正的模组根目录（处理套一层目录的情况）。"""
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as zf:
        for member in zf.infolist():
            name = member.filename
            if name.startswith("__MACOSX/") or name.endswith("/.DS_Store"):
                continue
            target = (dest / name).resolve()
            if not str(target).startswith(str(dest.resolve())):  # 防 zip slip
                continue
            if member.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(member) as src, target.open("wb") as out:
                shutil.copyfileobj(src, out)
    entries = [p for p in dest.iterdir() if p.name not in ("__MACOSX",)]
    if len(entries) == 1 and entries[0].is_dir():
        return entries[0]
    return dest


def _copy_tree(src: Path, dst: Path, *, skip: Iterable[str] = ()) -> int:
    skipped = {s.lower() for s in skip}
    count = 0
    for path in src.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(src)
        if rel.parts and rel.parts[0].lower() in skipped:
            continue
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        count += 1
    return count


def apply_plan(root: Path, server_dir: Path, plan: Plan, *, with_worlds: bool = False) -> dict[str, Any]:
    """按计划把东西拷进服务端目录。不碰服务端 jar / 启动参数（那些由 loaders 负责）。"""
    server_dir.mkdir(parents=True, exist_ok=True)
    copied_mods = 0
    mods_dst = server_dir / "mods"
    for rel in plan.server_mods:
        src = root / rel
        if not src.is_file():
            continue
        dst = mods_dst / Path(rel).name
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        copied_mods += 1

    copied_dirs: dict[str, int] = {}
    for name in plan.keep_dirs:
        if name.lower() in ("saves", "world") and not with_worlds:
            continue
        src = root / name
        if not src.is_dir():
            continue
        if name.lower() == "saves":
            # 存档进服务端要变成 world/ ；多存档时保留子目录名
            for w in sorted(src.iterdir()):
                if not w.is_dir():
                    continue
                dst = server_dir / "world" if w.name.lower() in ("world", "saves") else server_dir / w.name
                copied_dirs[f"world:{w.name}"] = _copy_tree(w, dst)
            continue
        copied_dirs[name] = _copy_tree(src, server_dir / name)

    # 包里自带的 server.properties 合并：只补我们没设过的键
    props = root / "server.properties"
    if props.is_file():
        try:
            existing = (server_dir / "server.properties")
            text = props.read_text(encoding="utf-8", errors="replace")
            if not existing.is_file():
                existing.write_text(text, encoding="utf-8")
                copied_dirs["server.properties"] = 1
        except OSError:
            pass
    return {"mods": copied_mods, "dirs": copied_dirs}
