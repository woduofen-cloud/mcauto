"""命令行入口."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import unicodedata
from pathlib import Path
from typing import Any, Iterable

from . import (
    __version__,
    geekbench as gb_mod,
    host as host_mod,
    installer,
    java as java_mod,
    loaders,
    manager,
    modrinth,
    mrpack,
    uninstall as uninstall_mod,
    update as update_mod,
    config,
    memory as memory_mod,
)
from .config import Settings, app_dir, load_settings, save_settings


# ---------------------------------------------------------------- 输出小工具


def _width(text: str) -> int:
    """终端显示宽度（中文算 2）。"""
    total = 0
    for ch in text:
        total += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return total


def _pad(text: str, width: int) -> str:
    return text + " " * max(0, width - _width(text))


def _ellipsis(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    if _width(text) <= limit:
        return text
    out = ""
    for ch in text:
        if _width(out + ch) > limit - 1:
            break
        out += ch
    return out + "…"


def table(rows: list[list[str]], headers: list[str]) -> str:
    widths = [_width(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], _width(cell))
    lines = ["  ".join(_pad(h, widths[i]) for i, h in enumerate(headers)).rstrip()]
    lines.append("  ".join("-" * widths[i] for i in range(len(headers))))
    for row in rows:
        lines.append("  ".join(_pad(c, widths[i]) for i, c in enumerate(row)).rstrip())
    return "\n".join(lines)


def human_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024:
            return f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}PB"


def human_count(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


# ---------------------------------------------------------------- 命令实现


def cmd_search(args, settings: Settings) -> int:
    loaders_filter = [args.loader] if args.loader else None
    total, packs = modrinth.search(
        args.query,
        project_type="modpack",
        loaders=loaders_filter,
        game_versions=[args.mc] if args.mc else None,
        server_side="required" if args.server_only else None,
        limit=args.limit,
        index=args.sort,
    )
    if args.json:
        print(json.dumps([p.__dict__ for p in packs], indent=2, ensure_ascii=False))
        return 0
    if not packs:
        print("没找到匹配的整合包。试试去掉 --mc/--loader 或换关键词。")
        return 1
    rows = []
    for p in packs:
        side = {"required": "服务端✓", "optional": "服务端~", "unsupported": "仅客户端"}.get(
            p.server_side, p.server_side
        )
        rows.append([
            p.slug,
            _ellipsis(p.title, 32),
            human_count(p.downloads),
            side,
            ",".join(p.loaders[:2]) or "-",
        ])
    print(table(rows, ["slug", "名称", "下载", "服务端", "加载器"]))
    print(f"\n共 {total:,} 个匹配，显示 {len(packs)} 个。安装: mcauto install <slug>")
    return 0


def cmd_crawl(args, settings: Settings) -> int:
    def progress(done: int, total: int) -> None:
        if sys.stderr.isatty():
            sys.stderr.write(f"\r  已抓取 {done}/{total} …")
            sys.stderr.flush()

    packs = modrinth.crawl(
        loaders=[args.loader] if args.loader else None,
        game_versions=[args.mc] if args.mc else None,
        server_only=not args.include_client_only,
        min_downloads=args.min_downloads,
        max_packs=args.limit,
        page_size=100,
        sort=args.sort,
        query=args.query,
        progress=progress,
    )
    if sys.stderr.isatty():
        sys.stderr.write("\r" + " " * 40 + "\r")
    out = Path(args.out).expanduser().resolve() if args.out else settings.data_dir / "crawl.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "count": len(packs),
        "filters": {
            "loader": args.loader,
            "mc": args.mc,
            "min_downloads": args.min_downloads,
            "server_only": not args.include_client_only,
            "sort": args.sort,
        },
        "packs": [p.__dict__ for p in packs],
    }
    out.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"抓到 {len(packs)} 个整合包 → {out}")
    if packs:
        rows = [
            [p.slug, _ellipsis(p.title, 34), human_count(p.downloads), ",".join(p.loaders[:2])]
            for p in packs[:15]
        ]
        print()
        print(table(rows, ["slug", "名称", "下载", "加载器"]))
        if len(packs) > 15:
            print(f"… 还有 {len(packs) - 15} 个，见 {out}")
    return 0


def cmd_info(args, settings: Settings) -> int:
    pack = modrinth.project(args.slug)
    versions = modrinth.versions(pack.slug or pack.id)
    print(f"{pack.title}  ({pack.slug})")
    print(f"  服务端支持: {pack.server_side}   客户端: {pack.client_side}")
    print(f"  下载 {pack.downloads:,}   关注 {pack.follows:,}")
    print(f"  {_ellipsis(pack.description, 100)}")
    if pack.source_url:
        print(f"  源码: {pack.source_url}")
    print(f"\n  共 {len(versions)} 个版本，最近 10 个:")
    rows = []
    for v in versions[:10]:
        rows.append([
            v.version_number,
            v.version_type,
            ",".join(v.game_versions[:3]),
            ",".join(v.loaders[:2]),
            v.date_published[:10],
        ])
    print(table(rows, ["版本", "类型", "MC", "加载器", "日期"]))
    print(f"\n安装: mcauto install {pack.slug}")
    return 0


def cmd_install(args, settings: Settings) -> int:
    inst = installer.install_modpack(
        settings,
        args.slug,
        version=args.version,
        mc=args.mc,
        loader=args.loader,
        name=args.name,
        target_dir=args.dir,
        memory=args.memory,
        port=args.port,
        workers=args.workers,
        accept_eula=True if args.accept_eula else None,
        install_java=not args.no_java,
        allow_beta=not args.stable_only,
        dry_run=args.dry_run,
    )
    if args.start:
        print()
        inst.start(accept_eula=True, echo=True)
    return 0


def cmd_server(args, settings: Settings) -> int:
    inst = installer.install_vanilla_server(
        settings,
        args.mc,
        kind=args.kind,
        name=args.name,
        target_dir=args.dir,
        memory=args.memory,
        port=args.port,
        accept_eula=True if args.accept_eula else None,
        install_java=not args.no_java,
    )
    if args.start:
        inst.start(accept_eula=True, echo=True)
    return 0


def cmd_list(args, settings: Settings) -> int:
    instances = manager.list_instances(settings)
    if args.json:
        print(json.dumps([i.status() for i in instances], indent=2, ensure_ascii=False))
        return 0
    if not instances:
        print(f"还没有服务器。数据目录: {settings.data_dir}")
        print("  装一个: mcauto install <slug>   或   mcauto server --kind paper --mc 1.21.1")
        return 0
    rows = []
    for inst in instances:
        st = inst.status()
        rows.append([
            st["name"],
            "运行中" if st["running"] else "已停止",
            st["pack"] or "-",
            st["minecraft"],
            f"{st['loaders']}".strip() or "-",
            st["memory"],
            str(st["port"]),
        ])
    print(table(rows, ["名称", "状态", "整合包", "MC", "加载器", "内存", "端口"]))
    print(f"\n数据目录: {settings.data_dir}")
    return 0


def cmd_status(args, settings: Settings) -> int:
    inst = manager.get_instance(settings, args.name)
    st = inst.status()
    print(f"{st['name']}")
    print(f"  状态    : {'运行中' if st['running'] else '已停止'}"
          + (f"  pid {st['pid']}" if st["pid"] else ""))
    print(f"  整合包  : {st['pack']} {st['pack_version']}".rstrip())
    print(f"  MC/加载器: {st['minecraft']} / {st['loaders']}")
    print(f"  内存    : {st['memory']}    端口: {st['port']}")
    print(f"  目录    : {st['path']}")
    print(f"  启动命令: {' '.join(inst.command())}")
    if st["running"]:
        print("\n  最近日志:")
        for line in inst.tail(12):
            print(f"    {line}")
    return 0


def cmd_start(args, settings: Settings) -> int:
    inst = manager.get_instance(settings, args.name)
    inst.start(
        foreground=args.foreground,
        accept_eula=True if args.accept_eula else None,
        wait_ready=not args.no_wait,
        ready_timeout=args.timeout,
        echo=True,
    )
    if args.foreground:
        print("前台运行中，Ctrl+C 结束（会尽量优雅关闭）")
        try:
            for line in inst.follow():
                print(line)
        except KeyboardInterrupt:
            print("\n正在关闭 …")
            inst.stop()
    else:
        print(f"已在后台启动。看日志: mcauto logs {inst.meta.name} -f")
    return 0


def cmd_stop(args, settings: Settings) -> int:
    inst = manager.get_instance(settings, args.name)
    if not inst.running:
        print(f"{inst.meta.name} 没有在运行")
        return 0
    inst.stop(timeout=args.timeout, echo=True)
    print("已停止")
    return 0


def cmd_restart(args, settings: Settings) -> int:
    inst = manager.get_instance(settings, args.name)
    if inst.running:
        inst.stop(echo=True)
    inst.start(foreground=args.foreground, accept_eula=True if args.accept_eula else None, echo=True)
    print(f"已重启。日志: mcauto logs {inst.meta.name} -f")
    return 0


def cmd_logs(args, settings: Settings) -> int:
    inst = manager.get_instance(settings, args.name)
    if args.follow:
        print(f"跟踪 {inst.log_path()}（Ctrl+C 退出）")
        try:
            for line in inst.follow():
                print(line)
        except KeyboardInterrupt:
            pass
        return 0
    for line in inst.tail(args.lines):
        print(line)
    return 0


def cmd_cmd(args, settings: Settings) -> int:
    inst = manager.get_instance(settings, args.name)
    text = " ".join(args.command)
    out = inst.send(text)
    if out:
        print(out)
    return 0


def cmd_update(args, settings: Settings) -> int:
    inst = manager.get_instance(settings, args.name)
    installer.update_instance(
        settings,
        inst,
        version=args.version,
        workers=args.workers,
        accept_eula=True if args.accept_eula else None,
        force=args.force,
    )
    return 0


def cmd_remove(args, settings: Settings) -> int:
    inst = manager.get_instance(settings, args.name)
    if inst.running and not args.force:
        raise SystemExit(f"{inst.meta.name} 正在运行，先 stop 或加 --force")
    if args.keep_files:
        inst.pid_path.unlink(missing_ok=True)
        (inst.path / manager.META_NAME).unlink(missing_ok=True)
        print(f"已取消登记，文件保留在 {inst.path}")
        return 0
    if not args.yes:
        answer = input(f"确认删除 {inst.path} 整个目录? [y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            print("已取消")
            return 1
    if inst.running:
        inst.stop(echo=False)
    shutil.rmtree(inst.path, ignore_errors=True)
    print(f"已删除 {inst.path}")
    return 0


def cmd_java(args, settings: Settings) -> int:
    if args.action == "list":
        found = java_mod.list_java(settings)
        if not found:
            print("没找到任何 Java。运行 mcauto java install 21")
            return 1
        rows = [[str(p), str(m) if m else "?"] for p, m in found]
        print(table(rows, ["路径", "主版本"]))
        return 0
    if args.action == "install":
        exe = java_mod.install_jdk(settings, args.major, log=print)
        print(f"装好了: {exe}")
        return 0
    raise SystemExit(f"未知动作 {args.action}")


def cmd_config(args, settings: Settings) -> int:
    if args.action == "show" or args.action is None:
        from dataclasses import asdict

        data = asdict(settings)
        data["data_dir"] = str(settings.data_dir)
        print(json.dumps(data, indent=2, ensure_ascii=False))
        print(f"\n配置文件: {settings.config_path}")
        return 0
    if args.action == "set":
        if not args.key or args.value is None:
            raise SystemExit("用法: mcauto config set <key> <value>")
        if not hasattr(settings, args.key) or args.key == "data_dir":
            valid = ", ".join(
                k for k in vars(settings) if k != "data_dir"
            )
            raise SystemExit(f"未知配置项 {args.key}\n可设置: {valid}")
        current = getattr(settings, args.key)
        try:
            if isinstance(current, bool):
                value: Any = str(args.value).lower() in ("1", "true", "yes", "on")
            elif isinstance(current, int):
                value = int(args.value)
            else:
                value = str(args.value)
        except ValueError as exc:
            raise SystemExit(f"值不合法: {exc}") from exc
        setattr(settings, args.key, value)
        path = save_settings(settings)
        print(f"{args.key} = {value}")
        print(f"已写入 {path}")
        return 0
    if args.action == "path":
        print(settings.config_path)
        return 0
    raise SystemExit(f"未知动作 {args.action}")


def cmd_inspect(args, settings: Settings) -> int:
    path = Path(args.path).expanduser().resolve()
    if not path.is_file():
        raise SystemExit(f"文件不存在: {path}")
    info = mrpack.inspect(path)
    for key, value in info.items():
        if key == "server_bytes":
            value = human_bytes(value)
        print(f"{key:>18}: {value}")
    return 0


def cmd_web(args, settings: Settings) -> int:
    from .web import serve

    return serve(settings, host=args.host or settings.web_host, port=args.port or settings.web_port)


def cmd_tune(args, settings: Settings) -> int:
    from . import tuning

    instances = manager.list_instances(settings)
    targets: list[str] = []
    if args.all:
        targets = [m.meta.name for m in instances]
    elif args.name:
        targets = [args.name]
    # 同一台机上开几个就给几份内存：不然两个实例都按整机 45% 要，一起跑就互相挤
    share = max(1, len(instances)) if (args.all or len(instances) > 1) else 1

    hw = tuning.detect(settings.data_dir)
    p = tuning.plan(hw, share=share)
    if args.json:
        print(json.dumps(p, ensure_ascii=False, indent=2))
        return 0
    print(tuning.format_plan(p))

    if not targets:
        print("\n只是建议，没改动任何文件。要写进服务器：mcauto tune <服务器名> --apply")
        return 0
    if not args.apply:
        print(f"\n目标：{', '.join(targets)}（加 --apply 才会真改）")
        return 0

    changed_any = False
    for name in targets:
        inst = manager.get_instance(settings, name)
        if inst.running:
            print(f"\n[跳过] {name}: 服务器正在运行，先 mcauto stop {name}")
            continue
        changes = tuning.apply_to(inst, p, write_props=not args.no_props)
        print(f"\n[{name}] 已更新 {len(changes)} 处：")
        for line in changes:
            print(f"  · {line}")
        changed_any = True
    if changed_any:
        print("\n下次启动生效。想立刻生效就 mcauto restart <服务器名>。")
    return 0


def cmd_backup(args, settings: Settings) -> int:
    from . import backup as backup_mod, policy as policy_mod

    action = args.action or "list"

    if action == "list":
        instances = (
            [manager.get_instance(settings, args.name)]
            if args.name
            else manager.list_instances(settings)
        )
        if not instances:
            print("还没有服务器。")
            return 0
        for inst in instances:
            rows = backup_mod.list_backups(inst.path)
            print(f"\n{inst.meta.name}  ({len(rows)} 份备份，目录 {inst.backup_dir})")
            if not rows:
                print("  还没有备份")
                continue
            for row in rows[: args.limit or 20]:
                print(f"  {row['mtime']}  {human_bytes(int(row['size'])):>10}  {row['name']}")
        return 0

    if not args.name:
        print("[错误] 需要服务器名：mcauto backup <create|restore|delete> <服务器名>")
        return 2
    inst = manager.get_instance(settings, args.name)
    pol = policy_mod.Policy.from_dict(inst.meta.policy)

    if action == "create":
        path = backup_mod.create(inst, policy=pol, reason="手动备份")
        if path is None:
            return 1
        print(f"已备份到 {path}")
        return 0

    if action == "restore":
        if not args.file:
            print("[错误] 需要备份文件名：mcauto backup restore <服务器> <文件名.zip>")
            return 2
        if inst.running:
            print(f"[错误] {inst.meta.name} 正在运行，先停止再还原")
            return 1
        backup_mod.restore(inst, args.file)
        print("还原完成。确认没问题就 mcauto start 看看。")
        return 0

    if action == "delete":
        target = inst.backup_dir / Path(args.file or "").name
        if not (args.file and target.is_file()):
            print(f"[错误] 没有这份备份：{target}")
            return 1
        target.unlink()
        print(f"已删除 {target.name}")
        return 0

    print(f"[错误] 未知动作 {action}")
    return 2


def cmd_policy(args, settings: Settings) -> int:
    """查看/修改托管策略。

    刻意不做成"一次 set 一堆开关"的复杂语法：``--set key=value`` 可以重复，
    值会走 policy.Policy 的同一套解析（布尔认 开/关/1/0/true/false）。
    """
    from . import policy as policy_mod

    if args.action == "show" and not args.name:
        instances = manager.list_instances(settings)
        if not instances:
            print("还没有服务器。")
            return 0
        for inst in instances:
            pol = policy_mod.Policy.from_dict(inst.meta.policy)
            print(f"\n{inst.meta.name}")
            for line in pol.describe():
                print(f"  · {line}")
        return 0

    if not args.name:
        print("[错误] 需要服务器名")
        return 2
    inst = manager.get_instance(settings, args.name)
    pol = policy_mod.Policy.from_dict(inst.meta.policy)

    if args.action == "show":
        print(f"{inst.meta.name} 的托管策略")
        for line in pol.describe():
            print(f"  · {line}")
        print("\n原始值：")
        print(json.dumps(pol.to_dict(), ensure_ascii=False, indent=2))
        return 0

    if args.action == "reset":
        inst.meta.policy = {}
        inst.save()
        print("已恢复默认策略")
        return 0

    # set
    raw = dict(inst.meta.policy)
    changed: list[str] = []
    preset = args.preset
    if preset in ("basic", "standard", "aggressive"):
        # 预设把常见组合一次配好，省得手敲十几个键。
        # 三个预设的取值必须和面板里 POLICY_PRESETS 完全一致，否则 CLI 和
        # 面板点同一个"标准"会得到两套规则（这个是踩过的坑）。
        if preset == "basic":
            raw.update(
                {"auto_start": True, "auto_restart": True, "restart_at": [],
                 "restart_announce": 120, "backup": True,
                 "backup_every_hours": 12, "backup_keep": 7}
            )
        elif preset == "standard":
            raw.update(
                {"auto_start": True, "auto_restart": True, "restart_at": ["04:00"],
                 "restart_announce": 300, "backup": True,
                 "backup_every_hours": 6, "backup_keep": 14}
            )
        else:
            raw.update(
                {"auto_start": True, "auto_restart": True, "restart_burst": 5,
                 "restart_at": ["04:00", "16:00"], "restart_announce": 600,
                 "backup": True, "backup_every_hours": 3, "backup_keep": 24}
            )
        changed.append(f"预设 {preset}")
    for item in args.set or []:
        if "=" not in item:
            print(f"[错误] {item!r} 要写成 key=value")
            return 2
        key, value = item.split("=", 1)
        key = key.strip()
        if key not in policy_mod.Policy().to_dict():
            print(f"[错误] 未知策略项 {key}")
            return 2
        raw[key] = value
        changed.append(f"{key}={value}")
    if not changed:
        print("什么都没改。用 --set key=value 或 --preset basic|standard|aggressive")
        return 0
    inst.meta.policy = raw
    inst.save()
    pol = policy_mod.Policy.from_dict(inst.meta.policy)
    print(f"{inst.meta.name} 策略已更新：")
    for line in pol.describe():
        print(f"  · {line}")
    return 0


def cmd_host(args, settings: Settings) -> int:
    from . import host as host_mod

    action = args.action or "run"
    if action == "status":
        # 没有常驻进程时也能看：读 host.log + 磁盘上的实例状态
        sup = host_mod.Supervisor(settings, echo=False)
        sup._refresh()  # noqa: SLF001 — 单次快照不需要起线程
        data = sup.status()
        print(f"托管实例：{len(data['instances'])}")
        for row in data["instances"]:
            state = "运行中" if row["running"] else "已停止"
            print(
                f"  {row['name']:<22} {state:<6} 自启={_yn(row['auto_start'])} "
                f"自动重启={_yn(row['auto_restart'])} "
                f"备份={row['backup_every_hours']:g}h/{row['backup_keep']}份"
            )
        return 0

    if action == "backup":
        sup = host_mod.Supervisor(settings, echo=True)
        sup._refresh()  # noqa: SLF001
        made = sup.backup_all()
        print(f"完成 {len(made)} 份备份：{', '.join(made) or '（无）'}")
        return 0

    # run：前台常驻
    sup = host_mod.Supervisor(settings, echo=True)
    print("托管守护进程运行中（Ctrl+C 退出）。规则见 mcauto policy show <服务器>。")
    try:
        sup.run_forever()
    except KeyboardInterrupt:
        pass
    finally:
        sup.stop()
    return 0


def cmd_monitor(args, settings: Settings) -> int:
    from .monitor import ALERT_LABELS, CHANNELS, Monitor

    monitor = Monitor(settings)
    if args.action == "install":
        result = monitor.install_release()
        print(f"已安装监控组件 {result['version']}：{result['asset']}。用 mcauto monitor configure 配置并启动。")
    elif args.action == "configure":
        import getpass

        if not sys.stdin.isatty():
            raise RuntimeError("请在交互式终端运行配置向导")
        status = monitor.status()
        cfg = status["config"]

        def value(label, current):
            return input(f"{label} [{current}]：").strip() or current

        def yes_no(label, enabled):
            answer = value(f"{label} (y/n)", "y" if enabled else "n").lower()
            if answer not in ("y", "n"):
                raise ValueError("请输入 y 或 n")
            return answer == "y"

        changes = {
            "interval_seconds": int(value("采样间隔（秒）", cfg["interval_seconds"])),
            "tps_threshold": float(value("TPS 告警阈值", cfg["tps_threshold"])),
            "low_samples": int(value("连续低 TPS 次数", cfg["low_samples"])),
            "startup_timeout_seconds": int(value("启动超时（秒）", cfg["startup_timeout_seconds"])),
        }
        alert_settings = dict(cfg["alert_settings"])
        for name in status["instances"]:
            current = status["alert_settings"][name]
            overrides = dict(alert_settings.get(name, {}))
            for kind, label in ALERT_LABELS.items():
                enabled = yes_no(f"{name} / {label}", current[kind])
                if enabled != current[kind]:
                    overrides[kind] = enabled
            if overrides:
                alert_settings[name] = overrides
        changes["alert_settings"] = alert_settings
        for channel, label, key, enabled in (
            ("pushplus", "PushPlus", "token", cfg["pushplus"]["token_set"]),
            ("smtp", "SMTP 邮件", "password", bool(cfg["smtp"]["host"])),
        ):
            enabled = yes_no(f"启用 {label}", enabled)
            prev = cfg[channel]
            if not enabled:
                changes[channel] = {key: "", **({"host": ""} if channel == "smtp" else {})}
                continue
            fields = {"topic": "群组编号（可选；输入 - 清除）"} if channel == "pushplus" else {
                "host": "邮件服务器", "port": "端口", "mode": "加密方式 tls/starttls",
                "username": "用户名（可选；输入 - 清除）", "sender": "发件地址", "recipient": "收件地址",
            }
            changes[channel] = {k: value(label, prev[k]) for k, label in fields.items()}
            for k in ("topic", "username"):
                if changes[channel].get(k) == "-":
                    changes[channel][k] = ""
            if channel == "smtp":
                changes[channel]["port"] = int(changes[channel]["port"])
                if not changes[channel]["username"]:
                    changes[channel][key] = ""
                    continue
            secret = getpass.getpass(f"{label} 凭据（留空保留）: ")
            if secret:
                changes[channel][key] = secret
        print(json.dumps(monitor.save(changes), ensure_ascii=False, indent=2))
    elif args.action == "test":
        channels = (args.channel,) if args.channel else CHANNELS
        if args.channel is None:
            cfg = monitor.status()["config"]
            enabled = {"pushplus": cfg["pushplus"]["token_set"], "smtp": bool(cfg["smtp"]["host"])}
            channels = tuple(channel for channel in channels if enabled[channel])
            if not channels:
                raise RuntimeError("没有可测试的渠道，请先完成监控配置向导")
        failed = False
        for channel in channels:
            try:
                print(f"{channel}: {monitor.test(channel)['detail']}")
            except RuntimeError as exc:
                print(f"{channel}: {exc}", file=sys.stderr)
                failed = True
        return int(failed)
    else:
        if args.action == "start":
            monitor.start()
        elif args.action == "stop":
            monitor.stop()
        print(json.dumps(monitor.status(), ensure_ascii=False, indent=2))
    return 0


def _yn(value: Any) -> str:
    return "开" if value else "关"


_LEVEL_TAG = {"error": "[错误]", "warn": "[警告]", "info": "[提示]", "ok": "[正常]"}
_GROUP_NAME = {"start": "启动", "net": "连通", "perf": "性能", "content": "内容"}


def cmd_doctor(args, settings: Settings) -> int:
    """开服体检：查出"开不起来 / 连不上 / 卡"的具体原因。"""
    from . import diagnose

    names = [args.name] if args.name else [i.meta.name for i in manager.list_instances(settings)]
    if not names:
        print("还没有服务器。先用 mcauto install 或 mcauto server 装一个。")
        return 1

    worst = 0
    for name in names:
        inst = manager.get_instance(settings, name)
        rep = diagnose.run(inst, settings)
        data = rep.summary()

        if args.json:
            import json

            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            print(f"\n{name}  评分 {data['score']}/100  "
                  f"错误 {data['errors']} · 警告 {data['warns']} · 正常 {data['ok']}")
            for group in ("start", "net", "perf", "content"):
                rows = [i for i in data["items"] if i["group"] == group]
                if not rows:
                    continue
                print(f"  ── {_GROUP_NAME.get(group, group)}")
                for it in rows:
                    print(f"    {_LEVEL_TAG.get(it['level'], it['level'])} {it['title']}")
                    if it["level"] in ("error", "warn"):
                        if it["detail"]:
                            for line in str(it["detail"]).splitlines():
                                print(f"           ? {line}")
                        if it["fix"]:
                            print(f"           → {it['fix']}")
                        if it["auto"]:
                            print(f"           (可用 --fix 自动修)")

        if args.fix:
            ids = [i["id"] for i in data["items"] if i["auto"]]
            # log_level / crash_hint 这类只是线索，没有确定性修复动作，跳过
            ids = [i for i in ids if i not in ("", None)]
            if not ids:
                print("  没有可以自动修的项目。")
            else:
                done = diagnose.fix(inst, settings, ids)
                for line in done:
                    print(f"  已修：{line}")

        worst = max(worst, data["errors"])
    return 1 if worst else 0


def cmd_bench(args, settings: Settings) -> int:
    """跑分：一次性世界里量启动、空载、实体负载、存盘四项。"""
    import json as _json

    from . import bench

    names = [args.name] if args.name else [i.meta.name for i in manager.list_instances(settings)]
    if not names:
        print("还没有服务器，先装一个（mcauto install / mcauto server）。")
        return 1

    worst = 0
    for name in names:
        inst = manager.get_instance(settings, name)
        if not args.json:
            print(f"\n=== {name} ===")
            print(f"  会用一次性世界 mcauto-bench-*，跑完删掉；你的存档不动。")
            print(f"  负载 {bench.ENTITY_COUNT} 只实体，全程约 1–3 分钟。")
        report = bench.run(inst, settings, keep=args.keep,
                           restart_after=(False if args.no_restart else None),
                           log=(lambda *_: None) if args.json else print)
        if args.json:
            print(_json.dumps(report, ensure_ascii=False, indent=2))
        else:
            for line in bench.summary(report):
                print(line)
        if not report.get("ok"):
            worst = 1
    return worst


def cmd_memory(args, settings: Settings) -> int:
    """实时内存：堆账本、谁在占、要不要还回去。"""
    from . import memory

    if args.virt:
        v = memory.virt_info()
        print(v.title)
        if v.note:
            print(f"  {v.note}")
        if v.howto:
            print(f"  → {v.howto}")
        return 0

    names = [args.name] if args.name else [i.meta.name for i in manager.list_instances(settings)]
    if not names:
        print("还没有服务器。")
        return 1

    for name in names:
        inst = manager.get_instance(settings, name)
        if args.mode:
            memory.apply(inst, args.mode, log=(lambda *_: None) if args.json else print)
        data = memory.live(inst)

        if args.json:
            import json

            print(json.dumps({"name": name, "live": data,
                              "advice": memory.advice(inst, live_data=data)},
                             ensure_ascii=False, indent=2))
            continue

        print(f"\n{name}  ({'运行中' if data['running'] else '已停止'})")
        if not data["running"]:
            print("  没在运行，读不到 JVM 的堆账本。")
            print(f"  配置：-Xmx {data['xmx_mb']} MB · -Xms {data['xms_mb']} MB · 模式 {data['mode']}")
            continue
        if not data["available"]:
            print(f"  {data['note']}")
            continue
        print(f"  堆   已用 {data['heap_used_mb']:.0f} MB / 提交 {data['heap_committed_mb']:.0f} MB"
              f" / 上限 {data['xmx_mb']} MB （占上限 {data['used_pct_of_max']:.1f}%）")
        print(f"  元空间 {data['metaspace_mb']:.0f} MB · 离堆 {data['off_heap_mb']:.0f} MB"
              f" · 进程 RSS {data['rss_mb']:.0f} MB")
        print(f"  模式 {data['mode']}（-Xms {data['xms_mb']} MB）"
              f"{'  ← 堆被钉死，内存不会还' if data['mode'] == 'pinned' else '  ← 空闲时会还给系统'}")
        for item in memory.advice(inst, live_data=data):
            if item["level"] == "ok":
                continue
            print(f"  [{item['level']}] {item['title']}")
            if item["fix"]:
                print(f"        → {item['fix']}")

        if args.gc:
            got = memory.gc(inst)
            print(f"  已 GC：{got['before_mb']:.0f} → {got['after_mb']:.0f} MB，"
                  f"省下 {got['freed_mb']:.0f} MB")
            print(f"       {got['note']}")

    return 0


def cmd_vendor(args, settings: Settings) -> int:
    """离线包状态：装没装、带了什么、能不能直接用。

    VPS 上跑一下就知道 `install` 会不会去下 190 MB 的 JDK——这也是
    离线包装完之后唯一的验收动作。
    """
    from . import java as java_mod
    from . import vendor

    base = vendor.root()
    print(vendor.describe())
    if base is None:
        print()
        print("  没有离线包。要带的话：在快机器上跑 `python _build_offline_pack.py`，")
        print("  把生成的 mcauto-offline-*.tar.gz 传上来解压，再 sh install-offline.sh。")
        return 1 if args.require else 0

    print(f"  根目录 {base}")
    data = vendor.manifest(base)
    if data.get("built"):
        print(f"  打包于 {data['built']}  ·  平台 {data.get('platform', '?')}"
              f"  ·  MC {', '.join(map(str, data.get('minecraft') or [])) or '?'}")

    # JDK：装了就该被 find_java 认到，否则等于没带
    jdks = vendor.jdk_dirs()
    if jdks:
        print(f"\n  JDK（{len(jdks)} 个可执行文件）")
        for path in jdks[:6]:
            home = path.parent.parent
            size = sum(f.stat().st_size for f in home.rglob("*") if f.is_file())
            print(f"    {path}  ·  {size / 1048576:.0f} MB")
        for need in (17, 21, 25):
            exe, major = java_mod.find_java(settings, need, exact=True)
            if exe is not None:
                print(f"    Java {need}: 已就绪 {exe}")
    else:
        print("\n  没有带 JDK —— 首次装包会去 Adoptium 下载（VPS 上很慢）")

    jars = list((base / "jars").glob("*")) if (base / "jars").is_dir() else []
    if jars:
        print(f"\n  jar（{len(jars)} 个）")
        by_kind: dict[str, list[dict]] = {}
        for item in data.get("files") or []:
            if item.get("kind") in ("paper", "vanilla", "fabric", "purpur", "forge", "neoforge"):
                by_kind.setdefault(item["kind"], []).append(item)
        for kind, items in sorted(by_kind.items()):
            names = ", ".join(i.get("name", "?") for i in items[:6])
            print(f"    {kind:<8} {len(items)} 个  {names}")
    else:
        print("\n  没有带服务器 jar —— 装 Paper/原版/Fabric 时会现下")

    meta = list((base / "meta").glob("*.json")) if (base / "meta").is_dir() else []
    print(f"\n  meta 缓存 {len(meta)} 个 JSON（断网时用来兜底解析版本清单）")
    if args.json:
        import json

        print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_autostart(args, settings: Settings) -> int:
    from . import winservice

    if args.action == "status":
        rows = winservice.status()
        if not rows:
            print("没有 mcauto 的开机任务。")
            return 0
        for row in rows:
            print(f"{row['name']:<28} {row['status']:<12} {row['run']:<24} {row['command'][:70]}")
        return 0

    python = args.python or sys.executable
    if args.action == "remove":
        removed = winservice.remove_all()
        print(f"删除 {len(removed)} 个任务：{', '.join(removed) or '（无）'}")
        return 0

    # 默认不建"每个服务器一个任务"：托管守护进程负责拉起服务器，
    # 两套机制同时启动会让两个 JVM 抢同一个世界目录（实机会坏档）。
    names = [args.name] if args.name else []
    created = winservice.install_all(
        python=python,
        settings=settings,
        servers=names,
        panel=not args.no_panel,
        host=args.host or settings.web_host,
        port=args.port or settings.web_port,
        as_system=args.system,
        headless=args.headless,
    )
    if not created:
        print("没有创建任何任务（没有服务器，而且 --no-panel）。")
        return 0
    for name, cmd in created:
        print(f"已创建 {name}: {cmd}")
    trigger = "开机（SYSTEM 账户）" if args.system else "当前用户登录时"
    print(f"\n触发条件：{trigger}。用 mcauto autostart status 查看。")
    return 0


# ---------------------------------------------------------------- 参数解析


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="mcauto",
        description="Minecraft 整合包/服务端自动化：搜索、安装、启动、更新。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""常用:
  mcauto search 优化 --server-only
  mcauto install cobblemon-fabric
  mcauto start cobblemon-fabric --accept-eula
  mcauto logs cobblemon-fabric -f
  mcauto web
""",
    )
    p.add_argument("--version", action="version", version=f"mcauto {__version__}")
    # 注意 dest 不能叫 "command"：cmd 子命令有自己的 positional 也叫 command，
    # 会把子命令名覆盖成 list，导致 HANDLERS[args.command] 报 unhashable type: 'list'。
    sub = p.add_subparsers(dest="subcommand", required=True)

    # search
    s = sub.add_parser("search", help="搜索整合包")
    s.add_argument("query", nargs="?", default="")
    s.add_argument("--loader", help="fabric / forge / neoforge / quilt")
    s.add_argument("--mc", help="Minecraft 版本，如 1.21.1")
    s.add_argument("--server-only", action="store_true", help="只看服务端可用的包")
    s.add_argument("--limit", type=int, default=15)
    s.add_argument("--sort", default="relevance",
                   choices=["relevance", "downloads", "follows", "newest", "updated"])
    s.add_argument("--json", action="store_true")

    c = sub.add_parser("crawl", help="批量抓取整合包清单（爬虫）")
    c.add_argument("--query", default="")
    c.add_argument("--loader")
    c.add_argument("--mc")
    c.add_argument("--min-downloads", type=int, default=0)
    c.add_argument("--include-client-only", action="store_true")
    c.add_argument("--limit", type=int, default=200)
    c.add_argument("--sort", default="downloads",
                   choices=["relevance", "downloads", "follows", "newest", "updated"])
    c.add_argument("--out", help="输出 JSON 路径")

    i = sub.add_parser("info", help="查看整合包详情与版本列表")
    i.add_argument("slug")

    ins = sub.add_parser("install", help="安装整合包为服务器")
    ins.add_argument("slug")
    ins.add_argument("--version", help="指定版本号或版本 id")
    ins.add_argument("--mc", help="限定 Minecraft 版本")
    ins.add_argument("--loader", help="限定加载器")
    ins.add_argument("--name", help="服务器名（默认用包 slug）")
    ins.add_argument("--dir", help="安装目录（默认 ~/.mcauto/servers/<name>）")
    ins.add_argument("--memory", help="堆内存，如 4G / 6144M")
    ins.add_argument("--port", type=int, help="服务器端口")
    ins.add_argument("--workers", type=int, help="并发下载线程数")
    ins.add_argument("--accept-eula", action="store_true")
    ins.add_argument("--no-java", action="store_true", help="不自动下载 Java")
    ins.add_argument("--stable-only", action="store_true", help="只选 release 版本")
    ins.add_argument("--dry-run", action="store_true")
    ins.add_argument("--start", action="store_true", help="装完立刻启动")

    sv = sub.add_parser("server", help="装非整合包服务端（Paper/Purpur/原版）")
    sv.add_argument("--kind", default="paper", choices=["paper", "purpur", "vanilla"])
    sv.add_argument("--mc", required=True)
    sv.add_argument("--name")
    sv.add_argument("--dir")
    sv.add_argument("--memory")
    sv.add_argument("--port", type=int)
    sv.add_argument("--accept-eula", action="store_true")
    sv.add_argument("--no-java", action="store_true")
    sv.add_argument("--start", action="store_true")

    ls = sub.add_parser("list", help="列出所有服务器")
    ls.add_argument("--json", action="store_true")

    st = sub.add_parser("status", help="单个服务器详情")
    st.add_argument("name")

    stt = sub.add_parser("start", help="启动服务器")
    stt.add_argument("name")
    stt.add_argument("-f", "--foreground", action="store_true", help="前台运行并跟踪日志")
    stt.add_argument("--accept-eula", action="store_true")
    stt.add_argument("--no-wait", action="store_true", help="不等待启动完成")
    stt.add_argument("--timeout", type=float, default=300.0)

    sp = sub.add_parser("stop", help="停止服务器")
    sp.add_argument("name")
    sp.add_argument("--timeout", type=float, default=90.0)

    rs = sub.add_parser("restart", help="重启服务器")
    rs.add_argument("name")
    rs.add_argument("-f", "--foreground", action="store_true")
    rs.add_argument("--accept-eula", action="store_true")

    lg = sub.add_parser("logs", help="查看日志")
    lg.add_argument("name")
    lg.add_argument("-f", "--follow", action="store_true")
    lg.add_argument("-n", "--lines", type=int, default=80)

    cm = sub.add_parser("cmd", help="向服务器发送控制台命令（需要 RCON）")
    cm.add_argument("name")
    cm.add_argument("command", nargs=argparse.REMAINDER)

    up = sub.add_parser("update", help="更新整合包到新版本")
    up.add_argument("name")
    up.add_argument("--version")
    up.add_argument("--workers", type=int)
    up.add_argument("--accept-eula", action="store_true")
    up.add_argument("--force", action="store_true")

    rm = sub.add_parser("remove", help="删除服务器")
    rm.add_argument("name")
    rm.add_argument("--keep-files", action="store_true", help="只取消登记，保留目录")
    rm.add_argument("--yes", action="store_true")
    rm.add_argument("--force", action="store_true")

    jv = sub.add_parser("java", help="管理 Java 运行时")
    jv.add_argument("action", choices=["list", "install"], nargs="?", default="list")
    jv.add_argument("major", nargs="?", type=int, default=21)

    cf = sub.add_parser("config", help="查看/修改配置")
    cf.add_argument("action", choices=["show", "set", "path"], nargs="?", default="show")
    cf.add_argument("key", nargs="?")
    cf.add_argument("value", nargs="?")

    ip = sub.add_parser("inspect", help="检查一个 .mrpack 文件")
    ip.add_argument("path")

    wb = sub.add_parser("web", help="启动网页面板")
    wb.add_argument("--host")
    wb.add_argument("--port", type=int)

    tn = sub.add_parser("tune", help="检测本机硬件，给出/写入性能与多核配置")
    tn.add_argument("name", nargs="?", help="要写入的服务器名（省略只显示建议）")
    tn.add_argument("--apply", action="store_true", help="真的写进服务器配置")
    tn.add_argument("--all", action="store_true", help="写入所有已停止的服务器")
    tn.add_argument("--no-props", action="store_true", help="只改内存/JVM，不动 server.properties")
    tn.add_argument("--json", action="store_true", help="机器可读输出")

    au = sub.add_parser("autostart", help="把面板和服务器挂成开机自启任务")
    au.add_argument("action", choices=["install", "remove", "status"], nargs="?", default="install")
    au.add_argument("--name", help="只给这个服务器建自启（省略=全部）")
    au.add_argument("--no-panel", action="store_true", help="不启动网页面板")
    au.add_argument("--host", help="面板监听地址，默认沿用配置")
    au.add_argument("--port", type=int, help="面板端口，默认沿用配置")
    au.add_argument("--system", action="store_true", help="用 SYSTEM 账户开机触发（无需登录，服务器推荐）")
    au.add_argument("--python", help="任务里用的 python.exe（默认当前解释器）")
    au.add_argument(
        "--headless",
        action="store_true",
        help="只跑托管守护进程（不开网页面板），服务器最小化部署用",
    )

    bk = sub.add_parser("backup", help="备份 / 还原存档（zip，自动轮转）")
    bk.add_argument("action", choices=["list", "create", "restore", "delete"], nargs="?", default="list")
    bk.add_argument("name", nargs="?", help="服务器名")
    bk.add_argument("file", nargs="?", help="备份文件名（restore/delete 用）")
    bk.add_argument("--limit", type=int, default=20, help="list 时显示多少条")

    po = sub.add_parser("policy", help="查看/修改托管策略（自动重启、定时重启、自动备份…）")
    po.add_argument("action", choices=["show", "set", "reset"], nargs="?", default="show")
    po.add_argument("name", nargs="?", help="服务器名")
    po.add_argument(
        "--set",
        action="append",
        metavar="KEY=VALUE",
        help="改一项，可重复。例如 --set auto_start=on --set restart_at=04:00,16:00",
    )
    po.add_argument(
        "--preset",
        choices=["basic", "standard", "aggressive"],
        help="一次套用一组常用规则",
    )

    ho = sub.add_parser("host", help="托管守护进程（自动重启 / 定时重启 / 自动备份的运行体）")
    ho.add_argument("action", choices=["run", "status", "backup"], nargs="?", default="run")

    mon = sub.add_parser("monitor", help="选装实例工作状态监控和通知")
    mon_sub = mon.add_subparsers(dest="action", required=True)
    mon_sub.add_parser("status", help="查看监控状态和配置")
    mon_sub.add_parser("configure", help="打开配置向导，保存后启动监控")
    mon_sub.add_parser("start", help="启动监控")
    mon_sub.add_parser("stop", help="正常停止监控")
    mon_sub.add_parser("install", help="从当前 mcauto 版本的 GitHub Release 安装监控程序")
    mon_sub.add_parser("test", help="发送测试通知").add_argument("channel", choices=["pushplus", "smtp"], nargs="?")

    dr = sub.add_parser("doctor", help="开服体检：查出开不起来 / 连不上 / 卡的原因，能自动修的自动修")
    dr.add_argument("name", nargs="?", help="只看这一台；不给就查全部")
    dr.add_argument("--fix", action="store_true", help="把可以自动修的项目直接修掉")
    dr.add_argument("--json", action="store_true", help="输出 JSON（给脚本用）")

    me = sub.add_parser("memory", help="实时内存：JVM 堆账本、谁在占、要不要把内存还回系统")
    me.add_argument("name", nargs="?", help="只看这一台；不给就看全部")
    me.add_argument("--gc", action="store_true",
                    help="顺手做一次 Full GC（会暂停服务端一小会儿，别当日常保养）")
    me.add_argument("--mode", choices=["pinned", "elastic"],
                    help="改堆模式：pinned=钉死（TPS 稳、内存不还）· elastic=还内存")
    me.add_argument("--virt", action="store_true",
                    help="只问这台机器是不是虚拟机、有没有气球驱动")
    me.add_argument("--json", action="store_true", help="输出 JSON（给脚本用）")

    bm = sub.add_parser("bench", help="跑分：在一次性世界里量启动/tick/存盘，给分数和历史对比")
    bm.add_argument("name", nargs="?", help="只跑这一台；不给就跑全部")
    bm.add_argument("--keep", action="store_true", help="保留跑分用的世界（默认跑完就删）")
    bm.add_argument("--no-restart", action="store_true", help="跑完不要把服务器重新开起来")
    bm.add_argument("--json", action="store_true", help="输出 JSON（给脚本用）")

    upg = sub.add_parser("upgrade", help="检查并升级 mcauto 自己（数据源是 GitHub Releases）")
    upg.add_argument("--check", action="store_true", help="只查有没有新版本，不下载")
    upg.add_argument("--force", action="store_true", help="忽略 6 小时缓存，强制查一次")
    upg.add_argument("--yes", action="store_true", help="不问了，直接下")
    upg.add_argument("--json", action="store_true", help="输出 JSON（给脚本用）")

    sa = sub.add_parser("stop-all", help="停止一切：所有服务器 + 守护进程 + 残留 java")
    sa.add_argument("--force", action="store_true", help="不听话的实例直接强杀")
    sa.add_argument("--json", action="store_true", help="输出 JSON（给脚本用）")

    rs = sub.add_parser("resume", help="恢复守护进程（撤销 stop-all 的挂起）")
    rs.add_argument("--json", action="store_true", help="输出 JSON（给脚本用）")

    un = sub.add_parser("uninstall", help="卸载 mcauto（生成脚本，等本进程退出后删除）")
    un.add_argument("--purge-data", action="store_true", help="连服务器实例、存档、备份一起删")
    un.add_argument("--yes", action="store_true", help="不再确认")
    un.add_argument("--dry-run", action="store_true", help="只打印计划，不动手")

    data_p = sub.add_parser("datadir", help="看/改数据目录位置（可迁移到别的盘）")
    data_p.add_argument("path", nargs="?", default=None, help="新目录；不填就显示当前")
    data_p.add_argument("--move", action="store_true", help="顺手把 servers/cache/jdk 搬过去")
    data_p.set_defaults(func=cmd_datadir)

    bal = sub.add_parser("balloon", help="气球驱动：能否真回收内存、怎么调")
    bal.add_argument("--instance", help="只调整指定实例的 JVM 堆（配合 --apply）")
    actions = bal.add_mutually_exclusive_group()
    actions.add_argument("--apply", action="store_true", help="切成弹性堆，下次启动生效")
    if sys.platform.startswith("linux"):
        actions.add_argument("--install-driver", action="store_true", help="加载已有的 Linux 气球模块")
        actions.add_argument("--uninstall-driver", action="store_true", help="确认风险后卸载 Linux 气球模块")
    bal.set_defaults(func=cmd_balloon)

    gb = sub.add_parser("geekbench", help="跑 Geekbench（LeGeekbench，仅 Linux）；不带参数看历史")
    gb.add_argument("version_pos", nargs="?", default="", help="5 / 6 / 7")
    gb.add_argument("--version", dest="version", default="", help="5 / 6 / 7")
    gb.add_argument("--json", action="store_true", help="输出 JSON（给脚本用）")

    vd = sub.add_parser("vendor", help="离线包状态：带没带 JDK/jar，装的时候还要不要下东西")
    vd.add_argument("--require", action="store_true", help="没有离线包时返回非 0（给安装脚本用）")
    vd.add_argument("--json", action="store_true", help="额外打印清单 JSON")

    return p


# ---------------------------------------------------------------- 升级自己


def cmd_upgrade(args: Any, settings: Settings) -> int:
    """查一眼 GitHub Releases，有新版本就下到 `.mcauto-update/` 并给出替换步骤。

    注意跟 `mcauto update` 的区别：那个是"把整合包升到新版本"，这个是"升 mcauto
    自己"。名字刻意分开，免得脚本里混用。
    """
    info = update_mod.check(settings, force=bool(getattr(args, "force", False)))
    if getattr(args, "json", False):
        print(json.dumps(info, ensure_ascii=False, indent=2))
    else:
        print(update_mod.describe(info))
        if info.get("url") and info.get("newer"):
            print(f"  发布页：{info['url']}")
        if info.get("error"):
            return 1
        if info.get("newer") and info.get("notes"):
            print("")
            print("更新说明（节选）：")
            for line in str(info["notes"]).splitlines()[:24]:
                print("  " + line)
    if getattr(args, "check", False) or not info.get("newer"):
        return 0

    pack_root = update_mod.pack_root_from_vendor()
    if not getattr(args, "yes", False):
        try:
            answer = input(f"\n下到 {pack_root} 并生成替换脚本？[y/N] ").strip().lower()
        except EOFError:
            return 1
        if answer not in ("y", "yes"):
            print("取消了。")
            return 1

    try:
        result = update_mod.apply(info, pack_root, progress=lambda done, total: None)
    except Exception as exc:  # noqa: BLE001
        print(f"下载/解包失败：{exc}")
        return 1
    print("")
    print(f"已经准备好在 {result['staged']}")
    print(f"下一步：{result['next']}")
    return 0


def cmd_stop_all(args: Any, settings: Settings) -> int:
    """停止一切：挂起守护进程、停所有实例、清残留 java。"""
    result = host_mod.stop_all(settings, force=bool(getattr(args, "force", False)))
    if getattr(args, "json", False):
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    print("守护进程已挂起（不会自启、重启、跑定时任务）")
    print(f"停掉的服务器：{', '.join(result['stopped']) or '（本来就没在跑）'}")
    if result["failed"]:
        print(f"没停干净的：{', '.join(result['failed'])}（加 --force 强杀）")
    if result["killed"]:
        print(f"清理残留 java：{', '.join(str(k) for k in result['killed'])}")
    return 0 if not result["failed"] else 1


def cmd_resume(args: Any, settings: Settings) -> int:
    """恢复守护进程。"""
    host_mod.set_paused(settings, False)
    if getattr(args, "json", False):
        print(json.dumps({"ok": True, "paused": False}))
    else:
        print("守护进程已恢复：自启、崩溃重启、定时任务照常")
    return 0


def cmd_uninstall(args: Any, settings: Settings) -> int:
    """卸载 mcauto。"""
    if getattr(args, "dry_run", False):
        info = uninstall_mod.plan(settings, purge_data=bool(getattr(args, "purge_data", False)))
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0
    return uninstall_mod.run(
        settings,
        purge_data=bool(getattr(args, "purge_data", False)),
        yes=bool(getattr(args, "yes", False)),
    )


def cmd_datadir(args, settings: Settings) -> int:
    """看/改数据目录（servers、jdk、cache、备份都在它下面）。"""
    if not getattr(args, "path", None):
        print(f"数据目录：{settings.data_dir}")
        print(f"便签文件：{config.pointer_path()}（改到别处时会出现）")
        print()
        print("改到别的盘：mcauto datadir D:\\mcauto          # 只改指针，不搬数据")
        print("            mcauto datadir D:\\mcauto --move   # 顺手把 servers/cache/jdk 搬过去")
        return 0
    result = config.set_data_dir(args.path, move=args.move, log=print)
    if result.get("same"):
        print(f"已经是这个目录了：{result['data_dir']}")
        return 0
    print(f"数据目录：{result.get('from', '')} → {result['data_dir']}")
    if result.get("moved"):
        print(f"搬过去：{', '.join(result['moved'])}")
    elif not args.move:
        print("只改了指针，旧目录里的东西没动（要搬就加 --move）。")
    print("重启 mcauto / 面板后生效。")
    return 0


def cmd_balloon(args, settings: Settings) -> int:
    """气球驱动：看清楚它现在能不能真回收内存，以及要怎么调。"""
    if args.instance is not None and not args.apply:
        raise ValueError("--instance 只能与 --apply 一起使用。")
    if getattr(args, "uninstall_driver", False):
        print(memory_mod.BALLOON_UNINSTALL_NOTICE)
        if input("输入 UNINSTALL 确认卸载：").strip() != "UNINSTALL":
            print("已取消。")
            return 1
        print(memory_mod.change_balloon_driver("uninstall", confirmation=memory_mod.BALLOON_UNINSTALL_CONFIRMATION)["detail"])
        return 0
    if getattr(args, "install_driver", False):
        print(memory_mod.change_balloon_driver("install")["detail"])
        return 0
    plan = memory_mod.balloon_plan()
    # VirtInfo.as_dict() 的形状：is_vm / hypervisor / balloon（bool）/ balloon_name / …
    # 这里以前按 {"vm": ..., "balloon": {"driver": ...}} 取，直接把 bool 当 dict 用了。
    virt = plan.get("virt") or {}
    if virt.get("is_vm"):
        where = f"虚拟机（{virt.get('hypervisor') or '未知平台'}）"
    else:
        where = "裸机"
    driver = virt.get("balloon_name") or ""
    shown = driver if virt.get("balloon") else "未检测到"
    print(f"虚拟化：{where}　气球驱动：{shown}")
    if plan["driver"]["reason"]:
        print(plan["driver"]["reason"])
    if plan.get("why"):
        print(plan["why"])
    steps = plan.get("steps") or []
    for idx, step in enumerate(steps, 1):
        print()
        print(f"{idx}. [{step['side']}] {step['title']}")
        print(f"   {step['detail']}")
        if step.get("cmd"):
            print(f"   $ {step['cmd']}")
    if args.apply:
        done = memory_mod.apply_balloon(settings, args.instance, log=print)
        print(f"新切弹性：{done['elastic']}；原已弹性：{done['already']}")
        if done["restart_required"]:
            print("对应实例下次启动时生效。")
    return 0


def cmd_geekbench(args: Any, settings: Settings) -> int:
    """看历史，或者跑一轮 Geekbench。"""
    version = (getattr(args, "version", "") or getattr(args, "version_pos", "") or "").strip()
    if not version:
        info = gb_mod.describe(settings)
        if getattr(args, "json", False):
            print(json.dumps(info, ensure_ascii=False, indent=2))
            return 0 if info.get("ok") else 1
        if not info.get("ok"):
            print(info.get("why", "这台机器上跑不了"))
            return 1
        print("可跑：Geekbench " + " / ".join(info["versions"]))
        hist = info.get("history") or []
        if not hist:
            print("还没有成绩。跑一轮：mcauto geekbench 6")
        for row in hist[:10]:
            extra = f"  {row['url']}" if row.get("url") else ""
            print(f"  {row['at']}  GB{row['version']}  单核 {row['single']}  多核 {row['multi']}{extra}")
        return 0
    try:
        result = gb_mod.run(settings, version)
    except Exception as exc:  # noqa: BLE001
        print(f"跑分失败：{exc}")
        return 1
    if getattr(args, "json", False):
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("single") or result.get("multi") else 1


HANDLERS = {
    "datadir": cmd_datadir,
    "balloon": cmd_balloon,
    "stop-all": cmd_stop_all,
    "stopall": cmd_stop_all,
    "resume": cmd_resume,
    "uninstall": cmd_uninstall,
    "geekbench": cmd_geekbench,
    "upgrade": cmd_upgrade,
    "search": cmd_search,
    "crawl": cmd_crawl,
    "info": cmd_info,
    "install": cmd_install,
    "server": cmd_server,
    "list": cmd_list,
    "status": cmd_status,
    "start": cmd_start,
    "stop": cmd_stop,
    "restart": cmd_restart,
    "logs": cmd_logs,
    "cmd": cmd_cmd,
    "update": cmd_update,
    "remove": cmd_remove,
    "java": cmd_java,
    "config": cmd_config,
    "inspect": cmd_inspect,
    "web": cmd_web,
    "tune": cmd_tune,
    "autostart": cmd_autostart,
    "backup": cmd_backup,
    "policy": cmd_policy,
    "host": cmd_host,
    "monitor": cmd_monitor,
    "doctor": cmd_doctor,
    "memory": cmd_memory,
    "bench": cmd_bench,
    "vendor": cmd_vendor,
}


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass

    parser = build_parser()
    args = parser.parse_args(argv)
    settings = load_settings()
    handler = HANDLERS.get(args.subcommand)
    if handler is None:
        parser.error(f"未知命令 {args.subcommand}")
        return 2
    try:
        return handler(args, settings)
    except KeyboardInterrupt:
        print("\n已中断", file=sys.stderr)
        return 130
    except (RuntimeError, FileNotFoundError, ValueError, OSError) as exc:
        print(f"\n[错误] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
