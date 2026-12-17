param(
    [string]$Server,
    [string]$CodexHome = $(if ($env:CODEX_HOME) {$env:CODEX_HOME} else {Join-Path $env:USERPROFILE '.codex'}),
    [ValidateRange(0,90)][int]$HistoryDays = 7,
    [switch]$IncludeUnscoped,
    [switch]$ShowMenu
)
$ErrorActionPreference = 'Stop'
$installDir = Join-Path $env:LOCALAPPDATA 'CodexUsageSync'
$bound = Test-Path -LiteralPath (Join-Path $installDir 'device.json')
$venv = Join-Path $installDir 'venv'
$python = Join-Path $venv 'Scripts\python.exe'
$launcher = Join-Path $installDir 'updater.py'
if ($ShowMenu -and $bound) {
    if ((Test-Path -LiteralPath $launcher -PathType Leaf) -and (Test-Path -LiteralPath $python -PathType Leaf)) {
        Write-Host '这台电脑已绑定。'
        Write-Host '1  更新并同步（回车）'
        Write-Host '2  打开看板'
        Write-Host '3  确认浏览器登录'
        Write-Host '4  显示登录码'
        $choice = (Read-Host '请选择').Trim()
        if ($choice -notin @('', '1')) {
            $operation = @{'2'='open';'3'='approve';'4'='login-code'}[$choice]
            if (-not $operation) { Write-Host '已取消。'; exit 0 }
            & $python -I $launcher $operation
            exit $LASTEXITCODE
        }
    } else {
        Write-Host '检测到旧版采集器，将保留原绑定并升级。'
    }
}
if (-not $bound -and -not $Server) {
    $addressFile = Join-Path $PSScriptRoot 'server-url.txt'
    if (-not (Test-Path -LiteralPath $addressFile)) {
        throw '从看板下载配置好的安装包，或用 install.ps1 -Server 指定看板的 HTTPS 地址。'
    }
    $Server = (Get-Content -Raw -Encoding UTF8 -LiteralPath $addressFile).Trim()
    if (-not $Server) { throw '安装包缺少看板地址。' }
}
New-Item -Type Directory -Force $installDir | Out-Null
function Test-CollectorRuntime([string]$RuntimeRoot) {
    $exe = Join-Path $RuntimeRoot 'Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $exe -PathType Leaf) -or
        -not (Test-Path -LiteralPath (Join-Path $RuntimeRoot 'Scripts\pythonw.exe') -PathType Leaf)) {
        return $false
    }
    $probe = 'import sys,ctypes,hashlib,sqlite3,ssl; assert sys.version_info >= (3,10); __import__("compression.zstd" if sys.version_info >= (3,14) else "zstandard")'
    # Pass the code on stdin: Windows PowerShell 5.1 strips quotes inside native arguments.
    try {
        $probe | & $exe -I - 2>$null | Out-Null
        return ($LASTEXITCODE -eq 0)
    } catch { return $false }
}

function Find-CollectorPython {
    foreach ($item in @('py.exe','python.exe')) {
        $cmd = Get-Command $item -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $cmd -or $cmd.Source -match '\\Microsoft\\WindowsApps\\') { continue }
        $arguments = if ($item -eq 'py.exe') { @('-3','-I','-') } else { @('-I','-') }
        try {
            $exe = 'import sys,venv; assert sys.version_info >= (3,10); print(sys.executable)' | & $cmd.Source @arguments 2>$null
            if ($LASTEXITCODE -eq 0 -and $exe -and (Test-Path -LiteralPath $exe -PathType Leaf)) { return $exe }
        } catch { continue }
    }
}

function Install-EmbeddedRuntime([string]$Stage) {
    # Release hashes: https://www.python.org/downloads/release/python-31411/
    $version = '3.14.11'
    $hashes = @{
        amd64 = '52b9775fe08eb7344068fb2ea161482cd78fdccbbe921603271cd60aaaec5964'
        win32 = 'f1543601436a99754e06c366269424551fe78fd204a17d08b159ff6e64ac0128'
        arm64 = 'e3468b4af2bec7dd6390a271f347213b1a18658b0bf33a9d2b73554a2fba536e'
    }
    $native = if ($env:PROCESSOR_ARCHITEW6432) { $env:PROCESSOR_ARCHITEW6432 } else { $env:PROCESSOR_ARCHITECTURE }
    $arch = switch ($native) {
        'AMD64' { 'amd64' }
        'x86'   { 'win32' }
        'ARM64' { 'arm64' }
        default { throw "不支持此 Windows 处理器架构 ($native)。" }
    }
    $url = "https://www.python.org/ftp/python/$version/python-$version-embed-$arch.zip"
    $archive = Join-Path $Stage 'python.zip'
    Write-Host "正在从 python.org 下载本机专用运行环境（Python $version）……"
    $ProgressPreference = 'SilentlyContinue'
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    Invoke-WebRequest -UseBasicParsing -Uri $url -MaximumRedirection 0 -TimeoutSec 90 -OutFile $archive
    if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne $hashes[$arch]) {
        throw '运行环境的 SHA-256 校验未通过，请重新运行安装。'
    }
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [IO.Compression.ZipFile]::ExtractToDirectory($archive, (Join-Path $Stage 'Scripts'))
    Remove-Item -LiteralPath $archive
}

function Initialize-CollectorRuntime([string]$InstallDir) {
    $installRoot = [IO.Path]::GetFullPath($InstallDir)
    $venv = Join-Path $installRoot 'venv'
    $lock = [IO.File]::Open((Join-Path $installRoot 'runtime.lock'),'OpenOrCreate','ReadWrite','None')
    $stage = $null
    try {
        if (Test-CollectorRuntime $venv) { return }
        $stage = Join-Path $installRoot ('runtime-stage-' + [guid]::NewGuid().ToString('N'))
        $null = New-Item -Type Directory -Path $stage
        $base = Find-CollectorPython
        if ($base) {
            try {
                & $base -I -m venv $stage | Out-Host
                if ($LASTEXITCODE -eq 0) {
                    $candidate = Join-Path $stage 'Scripts\python.exe'
                    if (-not (Test-CollectorRuntime $stage)) {
                        & $candidate -I -m pip install --disable-pip-version-check --timeout 10 --retries 1 --only-binary=:all: 'zstandard>=0.23,<1' | Out-Host
                    }
                }
            } catch { Write-Verbose '本机 Python 未能建立完整运行环境。' }
        }
        if (-not (Test-CollectorRuntime $stage)) {
            # Only remove a disposable stage this invocation created directly under InstallDir.
            if ([IO.Path]::GetDirectoryName([IO.Path]::GetFullPath($stage)) -ne $installRoot) { throw '临时目录无效。' }
            Remove-Item -LiteralPath $stage -Recurse -Force
            $null = New-Item -Type Directory -Path $stage
            Install-EmbeddedRuntime $stage
            if (-not (Test-CollectorRuntime $stage)) { throw '本机运行环境自检失败，请重新运行安装。' }
        }
        $prior = $null
        if (Test-Path -LiteralPath $venv) {
            # An existing broken environment may still contain user files. Keep it for recovery.
            $prior = Join-Path $installRoot ('venv-prior-' + [guid]::NewGuid().ToString('N'))
            if ([IO.Path]::GetDirectoryName($venv) -ne $installRoot -or [IO.Path]::GetDirectoryName($prior) -ne $installRoot) { throw '运行环境目录无效。' }
            Move-Item -LiteralPath $venv -Destination $prior
        }
        try {
            if ([IO.Path]::GetDirectoryName([IO.Path]::GetFullPath($stage)) -ne $installRoot -or [IO.Path]::GetDirectoryName($venv) -ne $installRoot) { throw '运行环境目录无效。' }
            Move-Item -LiteralPath $stage -Destination $venv
        } catch {
            if ($prior -and -not (Test-Path -LiteralPath $venv)) { Move-Item -LiteralPath $prior -Destination $venv }
            throw
        }
    } finally {
        if ($stage -and [IO.Path]::GetDirectoryName([IO.Path]::GetFullPath($stage)) -eq $installRoot -and (Test-Path -LiteralPath $stage)) {
            Remove-Item -LiteralPath $stage -Recurse -Force
        }
        $lock.Dispose()
    }
}

function Backup-CollectorShortcuts([string]$DesktopPath, [string]$InstallRoot) {
    if (-not $DesktopPath -or -not (Test-Path -LiteralPath $DesktopPath -PathType Container)) { return }
    $backup = Join-Path $InstallRoot 'previous-shortcuts'
    $windowed = Join-Path $InstallRoot 'venv\Scripts\pythonw.exe'
    $oldCollector = Join-Path $InstallRoot 'collector.py'
    $updater = Join-Path $InstallRoot 'updater.py'
    $links = @{
        'Codex 额度看板.lnk' = 'open'
        '确认看板登录.lnk' = 'approve'
        'Codex 看板登录码.lnk' = 'login-code'
    }
    foreach ($name in $links.Keys) {
        try {
            $source = Join-Path $DesktopPath $name
            $destination = Join-Path $backup $name
            if (-not (Test-Path -LiteralPath $source -PathType Leaf) -or (Test-Path -LiteralPath $destination)) { continue }
            if ((Get-Item -LiteralPath $source -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) { continue }
            $shell = New-Object -ComObject WScript.Shell
            $shortcut = $shell.CreateShortcut($source)
            $operation = $links[$name]
            if ($operation -eq 'login-code') {
                if ($shortcut.TargetPath -ne (Join-Path $InstallRoot '显示登录码.cmd') -or $shortcut.Arguments -cne '') { continue }
            } else {
                $allowed = @(('"{0}" {1}' -f $oldCollector,$operation), ('-I "{0}" {1}' -f $updater,$operation))
                if ($shortcut.TargetPath -ne $windowed -or $shortcut.Arguments -cnotin $allowed) { continue }
            }
            $folder = [IO.Directory]::CreateDirectory($backup)
            if ($folder.Attributes -band [IO.FileAttributes]::ReparsePoint) { continue }
            # File.Move never overwrites a previous backup.
            [IO.File]::Move($source, $destination)
        } catch { Write-Verbose '保留无法迁移的快捷方式。' }
    }
}

Initialize-CollectorRuntime $installDir
$collector = Join-Path $installDir 'collector.py'
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'collector.py') -Destination $collector -Force
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'updater.py') -Destination $launcher -Force
if (-not $bound) {
    $params = @('pair','--server',$Server,'--codex-home',$CodexHome,'--history-days',$HistoryDays)
    if ($IncludeUnscoped) { Write-Host '仅统计已确认属于共用账号的记录。' }
    & $python -I $launcher @params
    if ($LASTEXITCODE) { throw '绑定尚未完成，请按上方提示重新运行安装同步。' }
}
$pythonw = Join-Path $venv 'Scripts/pythonw.exe'
$openArgs = ('-I "{0}" open' -f $launcher)
$appProtocol = 'HKCU:\Software\Classes\codex-usage'
New-Item -Path $appProtocol -Force | Out-Null
Set-Item -LiteralPath $appProtocol -Value 'URL:Codex quota dashboard'
New-ItemProperty -LiteralPath $appProtocol -Name 'URL Protocol' -Value '' -PropertyType String -Force | Out-Null
$handler = New-Item -Path "$appProtocol\shell\open\command" -Force
# The browser may request only the preconfigured dashboard. Deliberately omit %1.
Set-Item -LiteralPath $handler.PSPath -Value ('"{0}" {1}' -f $pythonw,$openArgs)
$action = New-ScheduledTaskAction -Execute $pythonw -Argument ('-I "{0}" sync' -f $launcher)
$repeat = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(15) -RepetitionInterval (New-TimeSpan -Minutes 15)
$logon = New-ScheduledTaskTrigger -AtLogOn -User ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name)
$principal = New-ScheduledTaskPrincipal -UserId ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 30)
$taskName = 'CodexUsageSync-' + [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger @($repeat,$logon) -Settings $settings -Principal $principal -Force | Out-Null
try {
    Backup-CollectorShortcuts ([Environment]::GetFolderPath([Environment+SpecialFolder]::DesktopDirectory)) $installDir
} catch { Write-Verbose '已保留旧版快捷方式。' }
Write-Host '已设置每 15 分钟同步。正在同步用量……'
& $python -I $launcher sync
if ($LASTEXITCODE) {
    Write-Host '本次同步未完成。设备已绑定，15 分钟后会自动重试。'
    Write-Host "日志在 $installDir\sync.log"
    exit 1
}
Write-Host '同步完成。再次打开「安装同步」，选 2 打开看板，选 3 确认浏览器登录。'
