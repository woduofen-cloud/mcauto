# mcauto Windows Server 一键部署脚本
#
# 做的事情（每一步都会打印检测结果，失败就说清楚为什么）：
#   1. 环境检测    Windows 版本/是否 Server、CPU/内存/磁盘、长路径、端口占用
#   2. Python     找现成的 3.12+，没有就静默装一个（或 winget）
#   3. 目录+虚拟环境  建数据目录、venv、pip 装 mcauto[web]（可换国内镜像）
#   4. Java       用 mcauto 自己下 Temurin 21 / 25（按要开的版本决定）
#   5. 性能检测   按物理核/逻辑核/内存算出堆、GC 线程、视距，写进配置
#   6. 防火墙     放行面板端口 + 25565
#   7. 开机自启   面板和每个服务器各一个计划任务（-AsSystem 时无需登录）
#
# 全程幂等：重复跑不会把已有的服务器搞坏，只更新配置和任务。
#
# 用法（在解压出来的目录里）：
#   .\install.ps1                        # 默认装到 C:\mcauto，面板 8412
#   .\install.ps1 -DataDir D:\mcauto     # 换目录
#   .\install.ps1 -AsSystem              # 开机自启（SYSTEM，无需登录）
#   .\install.ps1 -Mirror aliyun         # pip 走阿里云镜像
#   .\install.ps1 -WhatIf                # 只检测，不落地
#   .\install.ps1 -MonitorAction configure     # 已部署：打开监控配置向导
#   .\install.ps1 -MonitorAction test          # 已部署：发送测试通知

[CmdletBinding()]
param(
    [string]$DataDir = "C:\mcauto",
    [int]$PanelPort = 8412,
    [string]$PanelHost = "0.0.0.0",
    [switch]$AsSystem,
    [switch]$SkipJava,
    [switch]$NoTasks,
    [switch]$NoFirewall,
    [switch]$SkipPythonInstall,
    [ValidateSet("auto", "none", "aliyun", "tsinghua", "ustc")]
    [string]$Mirror = "auto",
    [string]$PythonExe = "",
    [string]$SourceDir = "",
    [ValidateSet("install", "configure", "status", "test", "start", "stop")]
    [string]$MonitorAction = "",
    [string]$MonitorBinary = "",
    [switch]$WhatIf
)

# 注意：这里不能用 Stop。pip/venv 会把进度和警告写到 stderr，PowerShell 5.1 把它当成
# NativeCommandError，一开 Stop 就会在装依赖时莫名中断。所以改成 Continue + 每处显式查
# $LASTEXITCODE，需要提前失败的地方用 throw。
$ErrorActionPreference = "Continue"
$ProgressPreference = "SilentlyContinue"
$script:Step = 0
$script:Warnings = New-Object System.Collections.Generic.List[string]

function Say([string]$text, [string]$kind = "info") {
    $prefix = switch ($kind) {
        "step" { "==>" }
        "ok" { "  +" }
        "warn" { "  !" }
        "bad" { "  x" }
        default { "   " }
    }
    $color = switch ($kind) {
        "step" { "Cyan" }
        "ok" { "Green" }
        "warn" { "Yellow" }
        "bad" { "Red" }
        default { "Gray" }
    }
    Write-Host "$prefix $text" -ForegroundColor $color
}

function Step([string]$title) {
    $script:Step++
    Write-Host ""
    Write-Host "[$script:Step] $title" -ForegroundColor Cyan
}

function Warn([string]$text) {
    $script:Warnings.Add($text)
    Say $text "warn"
}

function Assert-Admin {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    $principal = New-Object Security.Principal.WindowsPrincipal($id)
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        if ($WhatIf) {
            Warn "不是管理员：-WhatIf 下继续，真装会失败（建目录、防火墙、计划任务都要管理员）"
            return
        }
        throw "需要管理员权限。请右键 Setup-Mcauto.cmd 选【以管理员身份运行】。"
    }
    Say "管理员权限 OK" "ok"
}

# ---------------------------------------------------------------- 1. 环境检测
function Test-Environment {
    Step "环境检测"

    $os = Get-CimInstance Win32_OperatingSystem
    $cs = Get-CimInstance Win32_ComputerSystem
    $cpu = Get-CimInstance Win32_Processor | Select-Object -First 1
    $isServer = $os.Caption -match "Server"
    $tag = ""
    if ($isServer) { $tag = "  [Server]" }
    Say ("系统     {0} (build {1}){2}" -f $os.Caption, $os.BuildNumber, $tag) "ok"
    Say ("CPU      {0}  物理 {1} 核 / 逻辑 {2} 核" -f $cpu.Name.Trim(), $cpu.NumberOfCores, $cpu.NumberOfLogicalProcessors) "ok"
    $ramGb = [math]::Round($cs.TotalPhysicalMemory / 1GB, 1)
    Say ("内存     {0} GB" -f $ramGb) "ok"

    $drive = (Split-Path -Qualifier $DataDir)
    if (-not $drive) { $drive = "C:" }
    $disk = Get-PSDrive -Name $drive.TrimEnd(':') -ErrorAction SilentlyContinue
    if ($disk) {
        $freeGb = [math]::Round($disk.Free / 1GB, 1)
        Say ("磁盘     {0} 剩余 {1} GB（规划 20 GB 以上比较稳）" -f $drive, $freeGb) "ok"
        if ($freeGb -lt 10) { Warn "磁盘剩余不足 10 GB，装大整合包会失败" }
    }

    if (-not [Environment]::Is64BitOperatingSystem) { Warn "不是 64 位系统，Minecraft 服务端跑不了" }

    # 长路径：整合包解压出来动辄几十层目录，没这个开关会中途报路径过长
    $lp = (Get-ItemProperty "HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem" -Name LongPathsEnabled -ErrorAction SilentlyContinue).LongPathsEnabled
    if ($lp -ne 1) {
        Warn "长路径支持没开（LongPathsEnabled=0），路径很深的整合包可能解压失败"
        if (-not $WhatIf) {
            try {
                Set-ItemProperty "HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem" -Name LongPathsEnabled -Value 1 -Force
                Say "已开启 LongPathsEnabled" "ok"
            } catch { Warn "开启长路径失败：$($_.Exception.Message)" }
        }
    } else {
        Say "长路径支持已开启" "ok"
    }

    if ($PSVersionTable.PSVersion.Major -lt 5) { Warn "PowerShell 版本太老（$($PSVersionTable.PSVersion)），建议 5.1+" }

    foreach ($port in @($PanelPort, 25565, 25575)) {
        $used = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
        if ($used) {
            $proc = (Get-Process -Id ($used | Select-Object -First 1).OwningProcess -ErrorAction SilentlyContinue).ProcessName
            if ($port -eq $PanelPort) { Warn "面板端口 $port 已被占用（$proc），换个 -PanelPort" }
            elseif ($port -eq 25565) { Say "25565 已被占用（$proc）：说明本机可能已经开着一个服务端，端口冲突时安装器会自动 +1" "warn" }
        }
    }

    if ($isServer -and -not $AsSystem) {
        Warn "Server 上建议加 -AsSystem：否则重启后必须有人登录一次才会自启"
    }
}

# ---------------------------------------------------------------- 2. Python
function Find-Python {
    Say "找现成的 Python 3.10+ …"
    $candidates = New-Object System.Collections.Generic.List[string]
    if ($PythonExe) { $candidates.Add($PythonExe) }
    foreach ($name in @("python", "python3")) {
        $cmd = Get-Command $name -ErrorAction SilentlyContinue
        if ($cmd) { $candidates.Add($cmd.Source) }
    }
    $pyLauncher = Get-Command "py" -ErrorAction SilentlyContinue
    if ($pyLauncher) {
        foreach ($v in @("-3.13", "-3.12", "-3.11", "-3.10", "-3")) {
            try {
                $out = & $pyLauncher.Source $v -c "import sys;print(sys.executable)" 2>$null
                if ($out) { $candidates.Add($out.Trim()) }
            } catch { }
        }
    }
    foreach ($root in @("$env:ProgramFiles\Python*", "$env:LOCALAPPDATA\Programs\Python\Python*", "C:\Python*")) {
        Get-ChildItem $root -Directory -ErrorAction SilentlyContinue | ForEach-Object {
            $exe = Join-Path $_.FullName "python.exe"
            if (Test-Path $exe) { $candidates.Add($exe) }
        }
    }

    foreach ($exe in ($candidates | Select-Object -Unique)) {
        if (-not (Test-Path $exe)) { continue }
        try {
            $ver = & $exe -c "import sys;print('%d.%d' % sys.version_info[:2])" 2>$null
            $bits = & $exe -c "import struct;print(struct.calcsize('P')*8)" 2>$null
        } catch { continue }
        if (-not $ver) { continue }
        $major, $minor = $ver.Split(".")
        if ([int]$major -eq 3 -and [int]$minor -ge 10 -and "$bits".Trim() -eq "64") {
            Say ("用 {0}（Python {1}，64 位）" -f $exe, $ver) "ok"
            return $exe
        }
        Say ("跳过 {0}（Python {1}，{2} 位）" -f $exe, $ver, $bits) "warn"
    }
    return $null
}

function Install-Python {
    Step "安装 Python 3.12"
    if ($SkipPythonInstall) { throw "没有可用的 Python，而且指定了 -SkipPythonInstall。请先装 Python 3.10+（勾 Add to PATH）。" }
    if ($WhatIf) { Say "（-WhatIf）会下载并静默安装 Python 3.12" "warn"; return $null }

    $winget = Get-Command winget -ErrorAction SilentlyContinue
    if ($winget) {
        Say "用 winget 装 Python 3.12 …"
        & $winget.Source install --id Python.Python.3.12 --silent --accept-package-agreements --accept-source-agreements --disable-interactivity
        Start-Sleep -Seconds 3
        $found = Find-Python
        if ($found) { return $found }
        Warn "winget 装完没找到 python.exe，改用手动下载"
    }

    $ver = "3.12.10"
    $url = "https://www.python.org/ftp/python/$ver/python-$ver-amd64.exe"
    $tmp = Join-Path $env:TEMP "python-$ver-amd64.exe"
    Say "下载 $url"
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    Invoke-WebRequest -Uri $url -OutFile $tmp -UseBasicParsing
    Say "静默安装（InstallAllUsers=1 + PrependPath）…"
    $args = @("/quiet", "InstallAllUsers=1", "PrependPath=1", "Include_pip=1", "Include_test=0", "/log", "$env:TEMP\python-install.log")
    $p = Start-Process -FilePath $tmp -ArgumentList $args -Wait -PassThru
    if ($p.ExitCode -ne 0) { throw "Python 安装器返回 $($p.ExitCode)，日志见 $env:TEMP\python-install.log" }
    $found = Find-Python
    if (-not $found) { throw "Python 装完了还是找不到，请看日志 $env:TEMP\python-install.log" }
    return $found
}

# ---------------------------------------------------------------- 3. 目录 + venv
function Install-Mcauto([string]$Python, [string]$Source) {
    Step "准备目录与虚拟环境"
    $venv = Join-Path $DataDir ".venv"
    if ($WhatIf) {
        Say "（-WhatIf）会建 $DataDir 和 $venv，并 pip 安装 $Source" "warn"
        return (Join-Path $venv "Scripts\python.exe")
    }

    New-Item -ItemType Directory -Force -Path $DataDir | Out-Null
    Say "数据目录 $DataDir" "ok"

    if (-not (Test-Path (Join-Path $venv "Scripts\python.exe"))) {
        Say "创建虚拟环境 $venv"
        & $Python -m venv $venv
        if ($LASTEXITCODE -ne 0) { throw "创建虚拟环境失败（退出码 $LASTEXITCODE）" }
    } else {
        Say "虚拟环境已存在，复用" "ok"
    }
    $vpy = Join-Path $venv "Scripts\python.exe"

    $indexArgs = @()
    switch ($Mirror) {
        "aliyun" { $indexArgs = @("-i", "https://mirrors.aliyun.com/pypi/simple/", "--trusted-host", "mirrors.aliyun.com") }
        "tsinghua" { $indexArgs = @("-i", "https://pypi.tuna.tsinghua.edu.cn/simple", "--trusted-host", "pypi.tuna.tsinghua.edu.cn") }
        "ustc" { $indexArgs = @("-i", "https://pypi.mirrors.ustc.edu.cn/simple", "--trusted-host", "pypi.mirrors.ustc.edu.cn") }
        "none" { $indexArgs = @() }
        default { $indexArgs = @() }
    }

    Say "升级 pip …"
    & $vpy -m pip install --upgrade pip wheel setuptools @indexArgs 2>&1 | Select-Object -Last 3 | ForEach-Object { Say $_ }
    if ($LASTEXITCODE -ne 0 -and $Mirror -eq "auto") {
        Warn "默认源升级 pip 失败，改阿里云镜像重试"
        $indexArgs = @("-i", "https://mirrors.aliyun.com/pypi/simple/", "--trusted-host", "mirrors.aliyun.com")
        & $vpy -m pip install --upgrade pip wheel setuptools @indexArgs 2>&1 | Select-Object -Last 3 | ForEach-Object { Say $_ }
    }

    Say "安装 mcauto[web]（含 fastapi/uvicorn）…"
    & $vpy -m pip install "${Source}[web]" @indexArgs 2>&1 | Select-Object -Last 6 | ForEach-Object { Say $_ }
    if ($LASTEXITCODE -ne 0) {
        Warn "装 [web] 失败，退回只装核心 + 单独装 web 依赖"
        & $vpy -m pip install $Source @indexArgs 2>&1 | Select-Object -Last 6 | ForEach-Object { Say $_ }
        & $vpy -m pip install "fastapi>=0.110" "uvicorn>=0.27" @indexArgs 2>&1 | Select-Object -Last 6 | ForEach-Object { Say $_ }
    }

    $check = & $vpy -c "import mcauto, fastapi, uvicorn; print('ok')" 2>&1
    if ("$check".Trim() -ne "ok") { throw "装完自检失败：$check" }
    Set-Content -LiteralPath (Join-Path $venv ".mcauto-managed-install") -Value "mcauto-managed-venv-v1" -Encoding Ascii
    Say "mcauto + 网页面板依赖就绪" "ok"
    return $vpy
}

# ---------------------------------------------------------------- 4. Java
function Install-Java([string]$Vpy) {
    Step "准备 Java 运行时"
    if ($SkipJava) { Say "按 -SkipJava 跳过（第一次启动服务器时会自动补）" "warn"; return }
    if ($WhatIf) { Say "（-WhatIf）会用 mcauto 下载 Temurin 21" "warn"; return }
    foreach ($major in @(21, 25)) {
        Say "检查 Java $major …"
        $out = & $Vpy -m mcauto.cli java list 2>&1
        $out | Where-Object { $_ -match "^\s*(C:|\/)" } | ForEach-Object { Say $_ }
        $has = $false
        foreach ($line in $out) {
            if ($line -match "\s(\d+)\s*$" -and [int]$Matches[1] -eq $major) { $has = $true }
        }
        if ($has) { Say "已有 Java $major" "ok"; continue }
        Say "下载 Temurin $major …"
        & $Vpy -m mcauto.cli java install $major 2>&1 | ForEach-Object { Say $_ }
        if ($LASTEXITCODE -ne 0) { Warn "Java $major 下载失败（不影响，装服务器时会再试）" }
    }
}

# ---------------------------------------------------------------- 5. 性能检测
function Invoke-Tuning([string]$Vpy) {
    Step "性能检测与自动配置"
    if ($WhatIf) { Say "（-WhatIf）会跑 mcauto tune 并把结果写进 config.json" "warn"; return }
    $json = & $Vpy -m mcauto.cli tune --json 2>&1
    try {
        $plan = $json | ConvertFrom-Json
    } catch {
        Warn "解析 tune 输出失败：$json"
        return
    }
    Say ("堆 {0}（{1} MB）" -f $plan.heap, $plan.heap_mb) "ok"
    $parallel = "?"
    $conc = "?"
    foreach ($flag in $plan.jvm_flags) {
        if ($flag -match "^\-XX:ParallelGCThreads=(\d+)$") { $parallel = $Matches[1] }
        if ($flag -match "^\-XX:ConcGCThreads=(\d+)$") { $conc = $Matches[1] }
    }
    Say ("GC：Parallel={0} Conc={1}；ActiveProcessorCount 按逻辑核写入" -f $parallel, $conc) "ok"
    foreach ($note in $plan.notes) { Say $note }

    # 数据目录只认 MCAUTO_HOME（config.json 里的 data_dir 会被忽略），所以写机器级环境变量，
    # 这样计划任务、别的 cmd 窗口、以后新装的 shell 都能找对地方。
    [Environment]::SetEnvironmentVariable("MCAUTO_HOME", $DataDir, "Machine")
    $env:MCAUTO_HOME = $DataDir
    Say "MCAUTO_HOME = $DataDir（机器级，已生效）" "ok"

    & $Vpy -m mcauto.cli config set server_port 25565 2>&1 | Out-Null
    & $Vpy -m mcauto.cli config set web_host $PanelHost 2>&1 | Out-Null
    & $Vpy -m mcauto.cli config set web_port $PanelPort 2>&1 | Out-Null
    Say "已写入 config.json（server_port / web_host / web_port）" "ok"

    # 已有服务器一并按新硬件重新算
    $list = & $Vpy -m mcauto.cli list 2>&1
    if ($list -match "没有") {
        Say "还没有服务器，等你在面板里装一个；装的时候会自动套用上面的参数" "ok"
    } else {
        Say "对已有服务器应用（只改内存/JVM/视距这类，不动你手改过的键）"
        & $Vpy -m mcauto.cli tune --all --apply 2>&1 | ForEach-Object { Say $_ }
    }
}

# ---------------------------------------------------------------- 6. 防火墙
function Add-FirewallRules {
    Step "防火墙"
    if ($NoFirewall) { Say "按 -NoFirewall 跳过" "warn"; return }
    if ($WhatIf) { Say "（-WhatIf）会放行面板 $PanelPort 和 25565/25575" "warn"; return }
    $rules = @(
        @{ Name = "mcauto panel $PanelPort"; Port = $PanelPort; Proto = "TCP" },
        @{ Name = "Minecraft 25565 TCP"; Port = 25565; Proto = "TCP" },
        @{ Name = "Minecraft 25565 UDP"; Port = 25565; Proto = "UDP" },
        @{ Name = "Minecraft RCON 25575"; Port = 25575; Proto = "TCP" }
    )
    foreach ($r in $rules) {
        $existing = Get-NetFirewallRule -DisplayName $r.Name -ErrorAction SilentlyContinue
        if ($existing) { Say ("已存在：{0}" -f $r.Name) "ok"; continue }
        try {
            New-NetFirewallRule -DisplayName $r.Name -Direction Inbound -Action Allow `
                -Protocol $r.Proto -LocalPort $r.Port -Profile Any | Out-Null
            Say ("已放行 {0}/{1}" -f $r.Port, $r.Proto) "ok"
        } catch { Warn ("放行 {0} 失败：{1}" -f $r.Port, $_.Exception.Message) }
    }
    if ($PanelPort -ne 8412 -or $PanelHost -eq "0.0.0.0") {
        Warn "面板开在 $PanelHost`:$PanelPort：公网可达时要设 MCAUTO_TOKEN，否则谁都能操作你的服务器"
    }
}

# ---------------------------------------------------------------- 7. 开机自启
function Add-Autostart([string]$Vpy) {
    Step "开机自启"
    if ($NoTasks) { Say "按 -NoTasks 跳过" "warn"; return }
    if ($WhatIf) { Say "（-WhatIf）会建一个计划任务：登录后拉起面板 + 托管守护进程" "warn"; return }
    # 只建一个任务：面板里带着托管守护进程。
    # 早先是"面板 + 每个服务器各一个"，两套机制会抢同一个世界目录（坏档）。
    $args = @("-m", "mcauto.cli", "autostart", "install", "--python", $Vpy,
        "--host", $PanelHost, "--port", "$PanelPort")
    if ($AsSystem) { $args += "--system" }
    & $Vpy @args 2>&1 | ForEach-Object { Say $_ }
}

# ---------------------------------------------------------------- 7.5 托管策略
function Set-HostingPolicy([string]$Vpy) {
    Step "托管策略"
    if ($WhatIf) { Say "（-WhatIf）会给每个服务器套「标准」策略" "warn"; return }
    $list = & $Vpy -m mcauto.cli list --json 2>$null | ConvertFrom-Json
    if (-not $list) { Say "还没有服务器，跳过（装完整合包后跑 mcauto policy set <名字> --preset standard）" "warn"; return }
    foreach ($item in $list) {
        $n = $item.name
        # 标准：开机自启 + 崩溃自动重启 + 每 6 小时备份留 14 份 + 每天 04:00 重启并提前公告
        & $Vpy -m mcauto.cli policy set $n --preset standard 2>&1 | ForEach-Object { Say $_ }
    }
}

if ($MonitorAction) {
    $monitorPython = Join-Path $DataDir ".venv\Scripts\python.exe"
    if ($WhatIf) { Say "（-WhatIf）会执行监控操作：$MonitorAction"; return }
    if (-not (Test-Path -LiteralPath $monitorPython -PathType Leaf)) { throw "请先部署 mcauto，或用 -DataDir 指定现有部署目录。" }
    $env:MCAUTO_HOME = $DataDir
    $monitorArgs = @("-m", "mcauto.cli", "monitor", $MonitorAction)
    if ($MonitorAction -eq "install") {
        if (-not $MonitorBinary) { throw "请用 -MonitorBinary 指定 mcauto-monitor.exe 路径。" }
        $monitorArgs += $MonitorBinary
    }
    & $monitorPython @monitorArgs
    exit $LASTEXITCODE
}

# ---------------------------------------------------------------- main
Write-Host ""
Write-Host "  mcauto Windows Server 部署器" -ForegroundColor Cyan
Write-Host "  Minecraft 整合包/服务端自动化" -ForegroundColor DarkGray
if ($WhatIf) { Write-Host "  *** -WhatIf：只检测不改动 ***" -ForegroundColor Yellow }

Assert-Admin
Test-Environment

$source = $SourceDir
if (-not $source) {
    # 三种摆法都要认：
    #   包根\source\mcauto\__init__.py   ← 一键包解压后的样子（最常见）
    #   脚本同级\mcauto\__init__.py      ← 直接把 install.ps1 放进源码根
    #   上两级\mcauto\__init__.py        ← 在 deploy\win\ 里跑开发版
    if (Test-Path (Join-Path $PSScriptRoot "source\mcauto\__init__.py")) {
        $source = (Join-Path $PSScriptRoot "source")
    }
    elseif (Test-Path (Join-Path $PSScriptRoot "mcauto\__init__.py")) {
        $source = $PSScriptRoot
    }
    else {
        $candidate = (Resolve-Path (Join-Path $PSScriptRoot "..\..") -ErrorAction SilentlyContinue)
        if ($candidate -and (Test-Path (Join-Path $candidate.Path "mcauto\__init__.py"))) {
            $source = $candidate.Path
        }
    }
}
if (-not $source -and -not $WhatIf) { throw "找不到 mcauto 源码目录（用 -SourceDir 指定）" }
Say "源码目录 $source" "ok"

Step "定位 Python"
$py = Find-Python
if (-not $py) { $py = Install-Python }
if (-not $py -and -not $WhatIf) { throw "没有可用的 Python" }

$vpy = Install-Mcauto -Python $py -Source $source
Install-Java $vpy
Invoke-Tuning $vpy
Set-HostingPolicy $vpy
Add-FirewallRules
Add-Autostart $vpy

# ---------------------------------------------------------------- 收尾
Write-Host ""
Write-Host "================ 完成 ================" -ForegroundColor Green
$ips = (Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Where-Object { $_.IPAddress -notmatch "^(127\.|169\.254\.)" }).IPAddress
Say "数据目录   $DataDir"
Say "Python     $vpy"
Say "面板       http://127.0.0.1:$PanelPort"
foreach ($ip in $ips) { Say "           http://${ip}:$PanelPort   （局域网/公网）" }
Say ""
Say "下一步：" "ok"
Say "  1) 打开面板 → 发现页搜整合包 → 点卡片安装（会自动下 Java、套用性能参数）"
Say "  2) 或者命令行：& `"$vpy`" -m mcauto.cli install <整合包slug> --accept-eula --start"
Say "  3) 改了配置：& `"$vpy`" -m mcauto.cli tune --all --apply"
Say "  4) 看自启：& `"$vpy`" -m mcauto.cli autostart status"
if ($script:Warnings.Count -gt 0) {
    Write-Host ""
    Say "需要注意的 $($script:Warnings.Count) 条：" "warn"
    foreach ($w in $script:Warnings) { Say $w "warn" }
}
Write-Host ""
