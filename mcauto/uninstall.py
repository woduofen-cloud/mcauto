"""卸载：把 mcauto 自己从这台机器上清干净。

这个模块只做两件事：**说清要删什么**，以及**写一个分离的脚本来删**。

为什么不自己删：Windows 上正在运行的 exe / 正在被占用的目录删不掉（"另一个程序正在使用此文件"），
而 mcauto 的 Python 代码就住在要删的那个目录里。所以流程是——先写一个小脚本到临时目录，
把它挂成独立进程，然后自己退出；脚本等父进程没了再动手。Linux 同理（sh + setsid）。

删除范围（默认）::

    <受管虚拟环境>/    部署脚本安装的 Python 程序与依赖
    <数据目录>/        服务器实例、备份、缓存、配置   ← 只有 --purge-data 才删

另外顺手清理：Windows 的计划任务与防火墙规则、Linux 的 systemd 单元。

用法::

    mcauto uninstall                 # 只删程序，保留服务器与备份，先问一遍
    mcauto uninstall --purge-data    # 连数据一起删（备份也没了，会二次确认）
    mcauto uninstall --dry-run       # 只打印计划，不动手
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from . import __version__
from .config import Settings


def pack_root() -> Path:
    """只允许删除由部署脚本标记、且正在运行本模块的专用虚拟环境。"""
    root = Path(sys.prefix).resolve()
    source = Path(__file__).resolve()
    marker = root / ".mcauto-managed-install"
    if (sys.prefix != sys.base_prefix and root.name == ".venv"
            and (root / "pyvenv.cfg").is_file()
            and source.is_relative_to(root) and source.parent.parent.name == "site-packages"
            and marker.is_file() and not marker.is_symlink()
            and marker.read_text(encoding="ascii").strip() == "mcauto-managed-venv-v1"):
        return root
    raise RuntimeError("未识别到 mcauto 受管安装；拒绝递归卸载。请使用原安装方式卸载。")


def _uninstall_paths(settings: Settings, purge_data: bool) -> tuple[Path, Path]:
    pack = pack_root()
    data = Path(settings.data_dir).resolve()
    if not purge_data and data.is_relative_to(pack):
        raise RuntimeError("数据目录位于程序目录内，无法安全保留；请先迁移数据。")
    if purge_data and data in (Path(data.anchor), Path.home().resolve()):
        raise RuntimeError("拒绝将文件系统根目录或用户主目录作为卸载数据目录。")
    return pack, data


def _human(path: Path) -> str:
    try:
        total = sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
    except OSError:
        return "（读不出来）"
    for unit in ("B", "KB", "MB", "GB"):
        if total < 1024 or unit == "GB":
            return f"{total:.1f} {unit}".replace(".0 ", " ")
        total /= 1024.0
    return f"{total:.1f} GB"


def plan(settings: Settings, *, purge_data: bool = False) -> dict[str, Any]:
    """卸载计划（给 CLI/面板展示，也用于 dry-run）。"""
    pack, data = _uninstall_paths(settings, purge_data)
    items: list[dict[str, str]] = []

    def add(kind: str, path: Path, note: str) -> None:
        if path.exists():
            items.append({"kind": kind, "path": str(path), "size": _human(path), "note": note})

    add("程序", pack, "受管 Python 虚拟环境")
    if purge_data:
        add("数据", data, "服务器实例、备份、缓存、配置")
        add("缓存", Path(settings.cache_dir), "下载缓存与着色器缓存")
    else:
        items.append(
            {
                "kind": "保留",
                "path": str(data),
                "size": _human(data) if data.exists() else "0",
                "note": "服务器与备份默认保留；要一起删就加 --purge-data",
            }
        )
    return {
        "version": __version__,
        "platform": sys.platform,
        "purge_data": purge_data,
        "pack": str(pack),
        "data": str(data),
        "items": items,
        "cleanup": _cleanup_targets(),
    }


def _cleanup_targets() -> list[str]:
    if sys.platform == "win32":
        return ["计划任务 mcauto*（若存在）", "防火墙规则 mcauto-*（若存在）"]
    return ["systemd 单元 mcauto@*.service（若存在）", "定时器 mcauto-update@*.timer（若存在）"]


# --------------------------------------------------------------------------- #
# 生成"延迟删除"脚本
# --------------------------------------------------------------------------- #

_PS = r"""# mcauto 卸载脚本（由 mcauto 自己生成，跑完自动删除）
$ErrorActionPreference = 'SilentlyContinue'
$pack  = '{pack}'
$data  = '{data}'
$purge = {purge}
$me    = $PID

function Say($msg) {{ Write-Host $msg }}

Say '等待 mcauto 退出…'
# 谁在用包目录就等谁（最多 30 秒）
for ($i = 0; $i -lt 60; $i++) {{
    $busy = @(Get-CimInstance Win32_Process |
        Where-Object {{ $_.ProcessId -ne $me -and $_.CommandLine -and $_.CommandLine.Contains($pack) }})
    if ($busy.Count -eq 0) {{ break }}
    Start-Sleep -Milliseconds 500
}}

Say '清理残留进程…'
Get-CimInstance Win32_Process -Filter "Name='java.exe'" |
    Where-Object {{ $_.CommandLine -and ($_.CommandLine.Contains($pack) -or $_.CommandLine.Contains($data)) }} |
    ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force }}
Get-Process -Name 'mcauto', 'mcauto-client', 'launcher' |
    Where-Object {{ $_.Path -and $_.Path.StartsWith($pack, 'OrdinalIgnoreCase') }} |
    ForEach-Object {{ Stop-Process -Id $_.Id -Force }}

Say '清理计划任务与防火墙规则…'
Get-ScheduledTask | Where-Object {{ $_.TaskName -like 'mcauto*' }} |
    ForEach-Object {{ Unregister-ScheduledTask -TaskName $_.TaskName -Confirm:$false }}
Get-NetFirewallRule | Where-Object {{ $_.DisplayName -like 'mcauto*' }} |
    ForEach-Object {{ Remove-NetFirewallRule -DisplayName $_.DisplayName -Confirm:$false }}

if ($purge) {{
    Say "删除数据目录 $data …"
    Remove-Item -LiteralPath $data -Recurse -Force
}}

Say "删除程序目录 $pack …"
Remove-Item -LiteralPath $pack -Recurse -Force

Say '完成。这个窗口 3 秒后自己关。'
Start-Sleep -Seconds 3
Remove-Item -LiteralPath $MyInvocation.MyCommand.Path -Force
"""

_SH = r"""#!/bin/sh
# mcauto 卸载脚本（由 mcauto 自己生成）
set -u
PACK={pack}
DATA={data}
PURGE={purge}
echo "等待 mcauto 退出…"
i=0
while [ $i -lt 60 ]; do
    if ! pgrep -f "$PACK" >/dev/null 2>&1; then break; fi
    sleep 0.5; i=$((i + 1))
done
echo "清理残留进程…"
pkill -9 -f "$PACK" 2>/dev/null
pkill -9 -f "$DATA" 2>/dev/null
echo "清理 systemd 单元…"
for u in $(systemctl list-units --all --plain --no-legend 'mcauto@*' 2>/dev/null | awk '{{print $1}}'); do
    systemctl disable --now "$u" >/dev/null 2>&1
    rm -f "/etc/systemd/system/$u" 2>/dev/null
done
if [ "$PURGE" = "1" ]; then
    echo "删除数据目录 $DATA …"
    rm -rf "$DATA"
fi
echo "删除程序目录 $PACK …"
rm -rf "$PACK"
systemctl daemon-reload >/dev/null 2>&1
echo "完成。"
rm -f "$0"
"""


def write_script(pack: Path, data: Path, *, purge_data: bool) -> Path:
    """把删除脚本写到临时目录，返回路径。"""
    tmp = Path(tempfile.gettempdir())
    if sys.platform == "win32":
        path = tmp / f"mcauto-uninstall-{os.getpid()}.ps1"
        body = _PS.format(pack=str(pack).replace("'", "''"), data=str(data).replace("'", "''"),
                          purge="$true" if purge_data else "$false")
        # PowerShell 5.1 按 ANSI 读无 BOM 的 UTF-8，中文会碎成乱码并吞掉引号
        path.write_bytes(b"\xef\xbb\xbf" + body.replace("\n", "\r\n").encode("utf-8"))
    else:
        path = tmp / f"mcauto-uninstall-{os.getpid()}.sh"
        path.write_text(
            _SH.format(pack=shlex.quote(str(pack)), data=shlex.quote(str(data)),
                       purge="1" if purge_data else "0"),
            encoding="utf-8",
            newline="\n",
        )
        path.chmod(0o755)
    return path


def launch(settings: Settings, *, purge_data: bool = False) -> Path:
    """写好脚本并挂成独立进程；调用方随后应尽快退出。"""
    pack, data = _uninstall_paths(settings, purge_data)
    script = write_script(pack, data, purge_data=purge_data)
    if sys.platform == "win32":
        flags = 0
        for name in ("DETACHED_PROCESS", "CREATE_NEW_PROCESS_GROUP", "CREATE_NO_WINDOW"):
            flags |= getattr(subprocess, name, 0)
        subprocess.Popen(  # noqa: S603 - 固定参数，不带用户输入
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
            creationflags=flags,
            close_fds=True,
        )
    else:
        subprocess.Popen(["/bin/sh", str(script)], start_new_session=True, close_fds=True)  # noqa: S603
    return script


def run(settings: Settings, *, purge_data: bool = False, yes: bool = False) -> int:
    """CLI 入口：打印计划 → 确认 → 起卸载脚本。"""
    info = plan(settings, purge_data=purge_data)
    print(f"mcauto {info['version']} · 卸载计划（{info['platform']}）\n")
    for item in info["items"]:
        print(f"  [{item['kind']}] {item['path']}  ({item['size']})")
        print(f"         {item['note']}")
    print("\n还会顺手清理：")
    for line in info["cleanup"]:
        print(f"  - {line}")
    if not purge_data:
        print("\n服务器实例与备份会保留；想一起删掉请加 --purge-data。")
    if info["purge_data"] and not yes:
        print("\n注意：--purge-data 会把所有服务器、世界存档和备份一起删掉，删了找不回来。")
    if not yes:
        answer = input("\n确认卸载？输入 yes 继续: ").strip().lower()
        if answer not in ("yes", "y"):
            print("已取消。")
            return 1
    script = launch(settings, purge_data=purge_data)
    print(f"\n卸载脚本：{script}")
    print("mcauto 现在退出，脚本会在包目录空出来后动手。窗口会自己关。")
    return 0
