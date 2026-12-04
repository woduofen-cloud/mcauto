"""实时内存视角：谁在吃内存、能不能还回去、气球驱动到底能不能用。

## 为什么需要这个模块

服务端的"内存占用"在面板上原来只有一个 RSS 数字（`stats.process_stats`）。这个数字会让
人做错决定：RSS 10 GB 时你会以为"堆给大了"，其实 JVM 只是**按 `-Xms` 把堆一次性提交
（commit）了**，真正在用的可能只有 600 MB。反过来 RSS 看着不高，堆却已经 95% —— 那是
要 OOM 的前兆。所以这里读的是 JVM 自己的账本（`jcmd <pid> GC.heap_info`），不是猜。

## "气球驱动"是什么，为什么这台机器上没有

气球驱动（balloon driver）是**虚拟机**里的东西：`virtio-balloon`（KVM/Proxmox）、
`vmmemctl`（VMware Tools）、`hv_balloon`（Hyper-V 集成服务）。它的作用是让 **hypervisor**
在物理机内存紧张时，让**客户机**把不用的页交还出来 —— 典型的战场是"同一台物理机上的 20
台 VPS 互借内存"。它有三个前提：

1. 你在虚拟机里（裸机上根本没有 hypervisor 去跟你议价）；
2. 客户机里装了那家的驱动/服务；
3. **内存的账本在宿主那边**，气球只是执行端。

所以：在自家电脑/独服上开 MC，气球驱动**一点都用不上** —— 没有谁在跟这层 OS 要内存。
真正能"把内存还回去"的是 JVM 自己：G1 在归还可提交页时受 `-Xms` 约束，`-Xms == -Xmx`
就等于告诉它"永远别还"。这才是本模块给的两个模式：

- ``pinned``（默认，也是 Aikar 的建议）：`-Xms == -Xmx`。堆一次性提交，GC 不会因为
  扩堆而停顿，TPS 最稳；代价是内存一直被占着。
- ``elastic``：降低 ``-Xms``，让 G1 可以定期检查是否能归还闲置内存。
  代价是负载上来时可能需要重新扩堆。

如果确实跑在虚拟机里、并且检测到气球服务，`advice()` 会给出对应的开启建议；否则它会
明说"这台是裸机，气球没意义，别看这个方向"——这比编一个"气球优化"按钮诚实。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from threading import Lock
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import stats, tuning

# ---------------------------------------------------------------- 虚拟机 / 气球

# Windows 侧：VMware 的 vmmemctl、Hyper-V 的 hv_balloon/hv_vss、VirtualBox 的 VBoxGuest
# Linux 侧：virtio_balloon（KVM/Proxmox/云厂商主力）、hv_balloon（Hyper-V）、vmw_balloon
_BALLOON_HINTS = {"balloon", "vmmemctl", "hv_balloon", "vmw_balloon", "virtio_balloon"}

# 各家气球的名字 → 宿主要怎么配合。气球是**双方**的事：客户机要有驱动，
# 宿主那边还得允许动态内存/气球设备存在，否则驱动装了也永远是 0。
_BALLOON_PEER = {
    "virtio_balloon": "KVM/Proxmox：虚拟机的内存设置里不要把「Ballooning」关掉；"
                      "`virsh dommemstat <域>` 能看到 `actual` 跟着变化才算生效",
    "hv_balloon": "Hyper-V：宿主 `Set-VMMemory -DynamicMemoryEnabled $true`，"
                  "客户机装 Integration Services（Linux 是 hyperv-daemons）",
    "vmw_balloon": "VMware：把虚拟机的「内存预留」调低（预留 = 100% 时气球被锁死），"
                   "客户机装 open-vm-tools",
    "vmmemctl": "VMware：同上，预留调低后 vmmemctl 才有页可收",
    "VBoxGuest": "VirtualBox：装增强功能包（VBoxGuestAdditions）",
    "vboxguest": "VirtualBox：装增强功能包（VBoxGuestAdditions）",
}

_VIRT_HINTS = {
    "vmware": "VMware",
    "virtualbox": "VirtualBox",
    "vbox": "VirtualBox",
    "kvm": "KVM / Proxmox",
    "qemu": "QEMU / KVM",
    "xen": "Xen",
    "hyper-v": "Hyper-V",
    "virtual machine": "Hyper-V / 通用虚拟机",
    "bochs": "Bochs",
    "microsoft-standard": "Hyper-V / WSL2",
    "wsl": "WSL2（Hyper-V）",
    "hv_balloon": "Hyper-V",
    "parallels": "Parallels",
    "openstack": "OpenStack",
    "amazon ec2": "AWS EC2",
    "alibaba": "阿里云 ECS",
    "tencent": "腾讯云 CVM",
    "huawei cloud": "华为云 ECS",
    "google compute": "GCP",
    "microsoft corporation virtual": "Hyper-V",
}

# 各家的气球/内存热插拔服务名（用于"检测到但没有启用"时的提示）
_BALLOON_HOWTO = {
    "VMware": "在 VMware 里把「内存」→ 预留调低，客户机装 VMware Tools 就有 vmmemctl。",
    "Hyper-V": "Hyper-V 的「动态内存」需要客户机启用 hv_balloon（集成服务默认带）。",
    "KVM / Proxmox": "Proxmox 里给这台 VM 打开 balloon 设备（默认开），客户机装 virtio-balloon 驱动。",
    "QEMU / KVM": "QEMU 里加 virtio-balloon-pci 设备，客户机装 virtio 驱动。",
    "VirtualBox": "VirtualBox 装增强功能（VBoxGuestAdditions）后才有内存气球。",
}


@dataclass
class VirtInfo:
    """这台机器是不是虚拟机、有没有气球驱动、以及该怎么用。"""

    is_vm: bool = False
    hypervisor: str = ""
    balloon: bool = False
    balloon_name: str = ""
    title: str = ""
    note: str = ""
    howto: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "is_vm": self.is_vm,
            "hypervisor": self.hypervisor,
            "balloon": self.balloon,
            "balloon_name": self.balloon_name,
            "title": self.title,
            "note": self.note,
            "howto": self.howto,
        }


def _machine_text() -> str:
    """把能拿到的"这台是什么机器"的线索拼成一串小写文本。"""
    parts: list[str] = []
    if os.name == "nt":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"SYSTEM\CurrentControlSet\Control\SystemInformation") as key:
                for name in ("SystemManufacturer", "SystemProductName", "BIOSVendor"):
                    try:
                        parts.append(str(winreg.QueryValueEx(key, name)[0]))
                    except OSError:
                        pass
        except Exception:  # noqa: BLE001 - 拿不到线索就当没有
            pass
    else:
        # /proc/version 是 WSL2 上唯一稳定的线索：它的 DMI 文件整个不存在，
        # 但内核串里有 "microsoft-standard-WSL2"。
        for path in ("/sys/class/dmi/id/sys_vendor", "/sys/class/dmi/id/product_name",
                     "/sys/class/dmi/id/board_vendor", "/proc/version"):
            try:
                parts.append(Path(path).read_text(encoding="utf-8", errors="replace").strip())
            except OSError:
                pass
    parts.append(tuning.detect().product or "")
    return " ".join(p for p in parts if p).lower()


def _find_balloon() -> tuple[bool, str]:
    """找气球驱动/服务。找到就返回 (True, 它的名字)。"""
    if os.name == "nt":
        try:
            import winreg

            root = r"SYSTEM\CurrentControlSet\Services"
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, root) as key:
                count = winreg.QueryInfoKey(key)[0]
                for i in range(count):
                    try:
                        name = winreg.EnumKey(key, i)
                    except OSError:
                        continue
                    low = name.lower()
                    if low in _BALLOON_HINTS:
                        return True, name
        except Exception:  # noqa: BLE001
            pass
        return False, ""
    for name in ("virtio_balloon", "hv_balloon", "vmw_balloon"):
        if Path("/sys/module", name).is_dir():
            return True, name
    driver = Path("/sys/bus/virtio/drivers/virtio_balloon")
    if any((dev / "driver").resolve() == driver
           for dev in Path("/sys/bus/virtio/devices").glob("*")):
        return True, "virtio_balloon"
    return False, ""


def balloon_state() -> dict[str, Any]:
    """气球的可观测状态。**只报能读到的，读不到就说读不到。**

    Linux 上尝试读取 sysfs 参数和 inflate/deflate 值；它们不是宿主实际回收量。
    """
    present, name = _find_balloon()
    out: dict[str, Any] = {"present": present, "driver": name, "params": {}, "note": ""}
    if not present:
        return out
    if os.name == "nt":
        out["note"] = "Windows 客户机：气球由 Hyper-V/VMware 的集成服务托管，没有可调的参数。"
        return out
    for param in ("deflate_on_oom", "reporting", "stable_pages_required", "free_page_reporting"):
        path = Path("/sys/module", name, "parameters", param)
        try:
            out["params"][param] = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
    # virtio：/sys/devices/.../virtio*/ 下会有 inflate/deflate 计数
    for dev in Path("/sys/bus/virtio/devices").glob("*/"):
        try:
            if (dev / "inflate").is_file() or (dev / "deflate").is_file():
                for field in ("inflate", "deflate"):
                    try:
                        out[field] = int((dev / field).read_text().strip())
                    except (OSError, ValueError):
                        pass
                break
        except OSError:
            continue
    out["note"] = _BALLOON_PEER.get(name, "已检测到气球驱动。")
    return out


def virt_info() -> VirtInfo:
    """判断虚拟机 + 气球驱动，并给出人话结论。

    这块的立场（被打过一次脸）：起初我以为"自家电脑开服，气球没意义"，于是把它写成了
    一条说明。但这东西是**给 VPS 用的软件的必备项**：KVM/Proxmox 上气球就是"这台 VM
    当前该占多少内存"的旋钮，宿主靠它把闲置内存借给别的租户。所以在 VPS 场景里正确的做法
    不是"提一句"，而是**把驱动、宿主侧配合、以及"JVM 先还页气球才吹得起来"这条因果链讲清**。
    """
    text = _machine_text()
    hyper = ""
    for needle, name in _VIRT_HINTS.items():
        if needle in text:
            hyper = name
            break
    balloon, bname = _find_balloon()
    if balloon and not hyper:
        hyper = {"hv_balloon": "Hyper-V", "vmw_balloon": "VMware",
                 "virtio_balloon": "VirtIO（按驱动推断）"}.get(bname, "未知虚拟化平台")
    info = VirtInfo(balloon=balloon, balloon_name=bname)
    if hyper:
        info.is_vm = True
        info.hypervisor = hyper
        if balloon:
            info.title = f"虚拟机（{hyper}）· 气球驱动已就位（{bname}）"
            info.note = (
                "弹性堆让 JVM 有余地归还闲置页；检测到驱动不代表宿主已开启动态内存或实际发生了回收。"
            )
            info.howto = _BALLOON_PEER.get(bname, "已检测到气球驱动。")
        else:
            info.title = f"虚拟机（{hyper}）· 没有气球驱动"
            info.note = "在虚拟机里但没找到气球驱动，宿主内存紧张时只能靠 swap。"
            info.howto = _BALLOON_HOWTO.get(hyper, "装该虚拟化平台的客户机工具/驱动后才有气球。")
    else:
        info.title = "裸机（没有 hypervisor）· 气球驱动用不上"
        info.note = ("气球驱动是虚拟机用来向宿主还内存的机制。这台是裸机，没有谁在跟操作系统"
                     "议价，所以开不了也没意义。想真的把内存还回系统，只能让 JVM 自己去还 —— "
                     "见下面的 pinned / elastic 两种堆模式。")
    return info


# ---------------------------------------------------------------- JVM 堆读数

_SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([KMGT]?)\s*$", re.I)
_UNIT_MB = {"": 1 / 1048576, "K": 1 / 1024, "M": 1, "G": 1024, "T": 1024 * 1024}


def parse_size(text: str) -> int:
    """把 ``5G`` / ``10240M`` / ``4096`` 解析成 MB。认不出来返回 0。"""
    m = _SIZE_RE.match(str(text or ""))
    if not m:
        return 0
    try:
        value = float(m.group(1)) * _UNIT_MB[m.group(2).upper()]
    except (KeyError, ValueError):
        return 0
    return int(round(value))


def _jcmd_path(inst: Any) -> str:
    """优先用这个实例自己的 JDK 里的 jcmd（版本必然对得上）。"""
    java = str(getattr(inst.meta, "java", "") or "")
    if java:
        cand = Path(java).with_name("jcmd.exe" if os.name == "nt" else "jcmd")
        if cand.is_file():
            return str(cand)
    found = shutil.which("jcmd")
    return found or ""


_KV = re.compile(r"([A-Za-z ]+?)\s+used\s+(\d+)K(?:,\s+committed\s+(\d+)K)?", re.I)


def heap_info(inst: Any, *, timeout: float = 8.0) -> dict[str, Any] | None:
    """读 JVM 自己的堆账本。拿不到就返回 None（绝不编数字）。"""
    pid = inst.pid()  # 注意是方法：每次都要重新读 pid 文件确认进程还活着
    if not pid:
        return None
    jcmd = _jcmd_path(inst)
    if not jcmd:
        return None
    try:
        proc = subprocess.run(
            [jcmd, str(pid), "GC.heap_info"],
            capture_output=True, text=True, timeout=timeout,
            encoding="utf-8", errors="replace",
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    return _parse_heap_info(proc.stdout)


def _parse_heap_info(text: str) -> dict[str, Any]:
    """解析 ``jcmd GC.heap_info``。

    不同收集器的输出不一样（G1 是 ``garbage-first heap   total 5242880K, used 533636K``，
    老收集器是 ``def new generation`` / ``ParOldGen`` 多段），所以这里只抓能通用的东西：
    第一处 ``total …, used …`` 当堆，外加 Metaspace 和 G1 的区域信息。
    """
    out: dict[str, Any] = {
        "collector": "", "heap_total_mb": 0.0, "heap_used_mb": 0.0,
        "metaspace_used_mb": 0.0, "metaspace_committed_mb": 0.0,
        "region_mb": 0.0, "young_regions": 0, "young_mb": 0.0,
        "survivor_regions": 0, "survivor_mb": 0.0, "raw": text.strip(),
    }
    if "garbage-first" in text:
        out["collector"] = "G1"
    elif "ZHeap" in text:
        out["collector"] = "ZGC"
    elif "gen" in text or "ParOld" in text:
        out["collector"] = "分代"

    total = re.search(r"total\s+(\d+)K,\s*used\s+(\d+)K", text)
    if total:
        out["heap_total_mb"] = round(int(total.group(1)) / 1024, 1)
        out["heap_used_mb"] = round(int(total.group(2)) / 1024, 1)

    meta = re.search(r"Metaspace\s+used\s+(\d+)K(?:,\s*committed\s+(\d+)K)?", text)
    if meta:
        out["metaspace_used_mb"] = round(int(meta.group(1)) / 1024, 1)
        out["metaspace_committed_mb"] = round(int(meta.group(2) or 0) / 1024, 1)

    region = re.search(r"region size\s+(\d+)K", text)
    if region:
        out["region_mb"] = round(int(region.group(1)) / 1024, 1)
    young = re.search(r"(\d+)\s+young\s+\((\d+)K\)", text)
    if young:
        out["young_regions"] = int(young.group(1))
        out["young_mb"] = round(int(young.group(2)) / 1024, 1)
    surv = re.search(r"(\d+)\s+survivors?\s+\((\d+)K\)", text)
    if surv:
        out["survivor_regions"] = int(surv.group(1))
        out["survivor_mb"] = round(int(surv.group(2)) / 1024, 1)
    return out


def configured_xms(inst: Any) -> int:
    """下次启动会使用的初始堆。"""
    heap = parse_size(inst.meta.memory)
    return elastic_xms(heap) if mode_of(inst) == "elastic" else heap


def mode_of(inst: Any) -> str:
    return "elastic" if inst.meta.memory_mode == "elastic" else "pinned"


def live(inst: Any) -> dict[str, Any]:
    """实时内存视图：JVM 堆 + 元空间 + RSS + 两者的差（离堆内存）。"""
    vm = virt_info()
    heap = heap_info(inst) if inst.running else None
    pid = inst.pid()
    proc = stats.process_stats(pid) if pid else None
    rss_mb = round(proc.rss_mb, 1) if proc else 0.0
    max_mb = parse_size(inst.meta.memory)
    data: dict[str, Any] = {
        "running": bool(inst.running),
        "available": heap is not None,
        "mode": mode_of(inst),
        "xms_mb": configured_xms(inst),
        "xmx_mb": max_mb,
        "rss_mb": rss_mb,
        "virt": vm.as_dict(),
    }
    if not heap:
        data.update(heap_used_mb=0.0, heap_committed_mb=0.0, metaspace_mb=0.0,
                    off_heap_mb=0.0, used_pct_of_max=0.0, used_pct_of_committed=0.0,
                    note="服务器没在运行，读不到 JVM 的账本。" if not inst.running
                    else "拿不到 jcmd 的输出（JDK 对得上吗？）。")
        return data
    used = heap["heap_used_mb"]
    committed = heap["heap_total_mb"]
    meta_c = heap["metaspace_committed_mb"] or heap["metaspace_used_mb"]
    data.update(
        collector=heap["collector"],
        heap_used_mb=used,
        heap_committed_mb=committed,
        metaspace_mb=heap["metaspace_used_mb"],
        region_mb=heap["region_mb"],
        young_regions=heap["young_regions"],
        young_mb=heap["young_mb"],
        survivor_mb=heap["survivor_mb"],
        # RSS 里扣掉堆和元空间，剩下的就是线程栈、直接缓冲、本地库、映射文件这些
        off_heap_mb=round(max(0.0, rss_mb - committed - meta_c), 1),
        used_pct_of_max=round(used / max_mb * 100, 1) if max_mb else 0.0,
        used_pct_of_committed=round(used / committed * 100, 1) if committed else 0.0,
        note="",
    )
    return data


def gc(inst: Any, *, timeout: float = 15.0) -> dict[str, Any]:
    """手动触发一次 Full GC，并回报省了多少。只在用户明确点按钮时调。"""
    if not inst.running:
        raise RuntimeError("服务器没在运行，没有堆可以回收。")
    before = heap_info(inst) or {}
    jcmd = _jcmd_path(inst)
    if not jcmd:
        raise RuntimeError("找不到 jcmd（这个实例的 JDK 目录里没有？）。")
    proc = subprocess.run(
        [jcmd, str(inst.pid()), "GC.run"], capture_output=True, text=True,
        timeout=timeout, encoding="utf-8", errors="replace",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"GC.run 失败：{(proc.stderr or proc.stdout).strip()[:200]}")
    after = heap_info(inst) or {}
    freed = round((before.get("heap_used_mb") or 0) - (after.get("heap_used_mb") or 0), 1)
    return {
        "before_mb": before.get("heap_used_mb") or 0.0,
        "after_mb": after.get("heap_used_mb") or 0.0,
        "freed_mb": freed,
        # 说清楚它是"暂停整个世界"的操作，别让用户当日常保养
        "note": "GC.run 会让服务端暂停一小会儿（大堆可能几十到几百毫秒）。它救不了内存泄漏，"
                "只是把已经没人引用的对象立刻收掉。",
    }


# ---------------------------------------------------------------- 堆模式

def elastic_xms(heap_mb: int) -> int:
    """弹性模式的初始堆：25%，但不少于 512 MB，且按 128 MB 对齐。"""
    target = max(512, int(heap_mb * 0.25))
    return min(heap_mb, max(512, (target // 128) * 128))


def apply(inst: Any, mode: str, *, log=print) -> list[str]:
    """切换堆模式并写回实例。返回人话的改动说明。"""
    mode = (mode or "").strip().lower()
    if mode not in ("pinned", "elastic"):
        raise ValueError("堆模式只能是 pinned 或 elastic")
    heap = parse_size(inst.meta.memory)
    if heap <= 0:
        raise ValueError("这个实例没有配堆大小（meta.memory 是空的）")
    old = mode_of(inst)
    inst.meta.memory_mode = mode
    inst.save()
    changes = [f"堆模式：{old} → {mode}"]
    if mode == "elastic":
        changes.append(f"初始堆 -Xms：{elastic_xms(heap)} MB；堆上限不变。")
    else:
        changes.append(f"-Xms 回到 {heap} MB（等于 -Xmx：GC 不再扩堆，TPS 更稳，但内存不还）")
    changes.append("改的是启动参数，下次启动生效。")
    log("；".join(changes))
    return changes


# ---------------------------------------------------------------- 建议

def advice(inst: Any, *, live_data: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """针对这个实例的内存建议。每条都带 id，能被体检/面板拿去当按钮。"""
    data = live_data or live(inst)
    out: list[dict[str, Any]] = []
    mode = data.get("mode") or "pinned"
    heap = data.get("xmx_mb") or parse_size(inst.meta.memory)
    used = data.get("heap_used_mb") or 0.0
    committed = data.get("heap_committed_mb") or 0.0
    rss = data.get("rss_mb") or 0.0
    pct_max = data.get("used_pct_of_max") or 0.0
    vm = data.get("virt") or {}

    if mode == "pinned" and heap >= 4096:
        out.append({
            "id": "memory_elastic", "level": "warn", "auto": "memory_elastic",
            "title": f"堆被钉在 {heap} MB（-Xms == -Xmx），内存不会还回系统",
            "detail": (f"现在提交了 {committed:.0f} MB，实际只用 {used:.0f} MB。"
                       "因为 -Xms 等于 -Xmx，G1 没有权限把空闲 region 还回去 —— "
                       "任务管理器里那个数字会一直保持。"),
            "fix": "切成弹性堆：降低 -Xms，并让 G1 定期检查能否归还闲置内存。",
        })
    if mode == "elastic" and pct_max >= 85:
        out.append({
            "id": "memory_tight", "level": "warn", "auto": "",
            "title": f"堆已用 {pct_max:.0f}%（{used:.0f} / {heap} MB），弹性模式下扩堆会有停顿",
            "detail": "弹性堆把初始堆压小了，负载上来时要先扩再收。用量长期贴着上限，"
                      "说明该给更大的堆，或者该看看是谁在吃。",
            "fix": "把堆调大一点，或者等负载稳定后再切回 pinned。",
        })
    if committed and used and used < committed * 0.3 and mode == "pinned":
        out.append({
            "id": "memory_oversized", "level": "info", "auto": "",
            "title": f"堆只用到 {data.get('used_pct_of_committed', 0):.0f}%，配得偏大",
            "detail": f"提交 {committed:.0f} MB，实际 {used:.0f} MB。配大了不是错，但会白占内存。",
            "fix": "确认过峰值没问题的话，可以把堆降到用量峰值的 1.5 倍左右。",
        })
    if (data.get("metaspace_mb") or 0) >= 512:
        out.append({
            "id": "memory_metaspace", "level": "info", "auto": "",
            "title": f"元空间 {data['metaspace_mb']:.0f} MB，偏大",
            "detail": "类元数据用得多，通常是 mod/插件数量多或某个动态生成类的库在膨胀。",
            "fix": "一般不用管；如果持续上涨才值得查具体 mod。",
        })
    if rss and committed and rss > committed * 1.6:
        out.append({
            "id": "memory_offheap", "level": "info", "auto": "",
            "title": f"进程 {rss:.0f} MB，堆只占 {committed:.0f} MB —— 离堆内存比堆还多",
            "detail": f"扣掉堆和元空间还差 {data.get('off_heap_mb', 0):.0f} MB，这些是线程栈、"
                      "直接缓冲（Netty/NIO）、本地库和映射文件。原版服一般不会这样，"
                      "整合包里的原生加速库会。",
            "fix": "如果这个差值持续增长，怀疑某个 mod 在泄漏本地内存（不是 JVM 堆，堆分析查不到）。",
        })
    if vm.get("is_vm") and vm.get("balloon"):
        # 这是 VPS 上最常见、也最容易被忽略的一条：驱动在，但 JVM 钉死堆，
        # 宿主来要内存时客户机没有空闲页可交，气球永远吹不起来。
        if mode == "pinned" and heap >= 2048:
            out.append({
                "id": "memory_balloon_pinned", "level": "warn", "auto": "memory_elastic",
                "title": f"检测到气球驱动（{vm.get('balloon_name')}），但 JVM 堆下限等于上限",
                "detail": "JVM 无法将堆缩到下限以下，可能减少客户机可归还给宿主的空闲内存。",
                "fix": "先把堆切成 elastic（JVM 会把页还给客户机），气球才可能把这些页还宿主。",
            })
        else:
            out.append({
                "id": "memory_balloon", "level": "ok", "auto": "",
                "title": f"气球驱动就位（{vm.get('balloon_name')}），弹性堆配合得上",
                "detail": vm.get("note") or "",
                "fix": vm.get("howto") or "",
            })
    elif vm.get("is_vm") and not vm.get("balloon"):
        out.append({
            "id": "memory_balloon_missing", "level": "info", "auto": "",
            "title": f"在虚拟机里（{vm.get('hypervisor')}）但没装气球驱动",
            "detail": vm.get("note") or "",
            "fix": vm.get("howto") or "装该平台的客户机工具/驱动。",
        })
    if not vm.get("is_vm"):
        out.append({
            "id": "memory_bare_metal", "level": "info", "auto": "",
            "title": "裸机：气球驱动用不上，别在这上面花时间",
            "detail": vm.get("note") or "",
            "fix": "要真的把内存还回系统，只能让 JVM 还 —— 也就是上面的弹性堆模式。",
        })
    return out


# ----- 气球驱动：把"能用"变成"怎么调" -----

_BALLOON_HOST_HINT = {
    "virtio_balloon": ("KVM / Proxmox / 云厂商", "virsh dommemstat <域> 能看到 actual 与 available；气球能不能真收页取决于宿主是否启用 free page reporting"),
    "hv_balloon": ("Hyper-V / Windows Server 虚拟化", "Set-VMMemory -DynamicMemoryEnabled $true，Startup/Maximum 都要设；客户机里 -Xmx 死钉时气球收不到东西"),
    "vmw_balloon": ("VMware ESXi", "预留（Reservation）不要设成 100%，否则气球没余量可回收"),
    "vboxguest": ("VirtualBox", "客户机里装 Guest Additions，宿主侧内存标为动态"),
}


def balloon_plan() -> dict:
    """查询气球状态、操作能力和部署提示。"""
    info = virt_info()
    report = {"virt": info.as_dict(), "driver": driver_status(info)}
    plan: list[dict] = []
    if not info.is_vm:
        return {
            **report,
            "steps": [],
            "why": "这台不是虚拟机，气球驱动在这里没有意义（它只在虚拟化下由宿主控制）。",
        }
    if not info.balloon:
        plan.append({
            "side": "客户机",
            "title": "核对宿主的气球设备和客户机驱动",
            "detail": info.howto,
            "cmd": "",
        })
        return {**report, "steps": plan, "why": "未检测到气球驱动；请核对宿主配置与客户机驱动。"}
    host, hint = _BALLOON_HOST_HINT.get(
        info.balloon_name, ("虚拟机宿主", "按你的虚拟化平台看内存回收统计")
    )
    plan.append({"side": "宿主", "title": f"{host}：开启动态内存", "detail": hint, "cmd": ""})
    plan.append({
        "side": "客户机",
        "title": "JVM 别把堆钉死（关键一步）",
        "detail": "降低初始堆为 JVM 归还闲置页留出空间；宿主是否回收仍取决于虚拟化平台。",
        "cmd": "mcauto balloon --apply --instance <服务器名>",
    })
    plan.append({
        "side": "客户机",
        "title": "留出可回收余量",
        "detail": "堆上限压到物理内存的 60%~70%，剩下留给内核页缓存和气球；否则一收就把 JVM 逼到 GC 抖动。",
        "cmd": "mcauto memory",
    })
    return {**report, "steps": plan, "why": ""}


def apply_balloon(settings: Settings, instance: str | None = None, *, log=print) -> dict:
    """切换指定实例（省略时为全部）。"""
    from . import manager

    instances = [manager.get_instance(settings, instance)] if instance is not None else manager.list_instances(settings)
    done: list[str] = []
    skipped: list[str] = []
    for inst in instances:
        if mode_of(inst) == "elastic":
            skipped.append(inst.meta.name)
            continue
        apply(inst, "elastic", log=log)
        done.append(inst.meta.name)
    return {"ok": True, "elastic": done, "already": skipped, "restart_required": bool(done)}


BALLOON_UNINSTALL_CONFIRMATION = "balloon-unload-v1"
BALLOON_UNINSTALL_NOTICE = (
    "卸载前请确认服务商允许此操作。各服务商条款不同，违规可能导致停机、暂停服务或封禁账号；"
    "卸载也可能导致动态内存失效、内存不足或业务中断。请先备份并确认有恢复入口。"
    "因违反服务条款或卸载驱动造成的处罚和损失由操作者承担；在法律允许的范围内，mcauto 不承担责任。"
)
_DRIVER_MODULES = {"virtio_balloon", "hv_balloon", "vmw_balloon"}
_DRIVER_LOCK = Lock()


def _driver_tool(action: str) -> str | None:
    return shutil.which("modprobe" if action == "install" else "rmmod", path="/usr/sbin:/sbin:/usr/bin:/bin")


def _module_loaded(module: str) -> bool:
    return any(fields[0] == module for line in Path("/proc/modules").read_text().splitlines()
               if (fields := line.split(maxsplit=1)))


def driver_status(info: VirtInfo | None = None) -> dict[str, Any]:
    linux = sys.platform.startswith("linux")
    out = {"linux": linux, "module": "", "loaded": False, "can_install": False,
           "can_uninstall": False, "reason": "", "disclaimer": BALLOON_UNINSTALL_NOTICE,
           "confirmation": BALLOON_UNINSTALL_CONFIRMATION}
    if not linux:
        out["reason"] = "请按服务商或虚拟化平台指引管理客户机驱动。"
        return out
    info = info or virt_info()
    hyper = info.hypervisor.lower()
    module = info.balloon_name if info.balloon_name in _DRIVER_MODULES else ""
    if not module:
        if "kvm" in hyper or "proxmox" in hyper:
            module = "virtio_balloon"
        elif hyper == "hyper-v":
            module = "hv_balloon"
        elif hyper == "vmware":
            module = "vmw_balloon"
    if not info.is_vm or not module or "wsl" in hyper:
        out["reason"] = "只自动管理可明确识别的 KVM/Proxmox、Hyper-V 或 VMware 专用气球模块。"
        return out
    out["module"] = module
    try:
        loaded = _module_loaded(module)
    except OSError:
        out["reason"] = "无法读取 Linux 内核模块状态。"
        return out
    out["loaded"] = loaded
    action = "uninstall" if loaded else "install"
    if info.balloon and info.balloon_name == module and not loaded:
        out["reason"] = "气球驱动可能内建于内核，不能卸载。"
    elif os.geteuid() != 0 or not _driver_tool(action):
        out["reason"] = "需要管理员权限和系统模块管理工具；不会自动提权。"
    else:
        out[f"can_{action}"] = True
    return out


def change_balloon_driver(action: str, *, confirmation: str = "") -> dict:
    if action not in ("install", "uninstall"):
        raise ValueError("气球驱动操作无效。")
    if action == "uninstall" and confirmation != BALLOON_UNINSTALL_CONFIRMATION:
        raise ValueError(BALLOON_UNINSTALL_NOTICE)
    with _DRIVER_LOCK:
        status = driver_status()
        tool = _driver_tool(action) if status["linux"] else None
        module = status["module"]
        if not status[f"can_{action}"] or not tool or module not in _DRIVER_MODULES:
            raise RuntimeError(status["reason"] or "当前模块状态不支持此操作。")
        options = ["--ignore-install"] if action == "install" else []
        try:
            subprocess.run([tool, *options, "--", module], check=True, capture_output=True,
                           text=True, errors="replace", timeout=15)
            if _module_loaded(module) != (action == "install"):
                raise RuntimeError("命令已返回，但未能确认内核模块状态；请检查系统日志。")
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(f"内核模块操作失败：{(exc.stderr or '').strip() or exc.returncode}") from exc
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"无法完成内核模块操作：{exc}") from exc
        return {"ok": True, "detail": "模块已加载；是否回收由宿主决定。" if action == "install"
                else "模块已卸载；重启或系统自动加载后可能恢复。"}
