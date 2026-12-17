param(
    [string]$Server,
    [string]$CodexHome = $(if ($env:CODEX_HOME) {$env:CODEX_HOME} else {Join-Path $env:USERPROFILE '.codex'}),
    [ValidateRange(0,90)][int]$HistoryDays = 7,
    [switch]$IncludeUnscoped,
    [switch]$ShowMenu,
    [switch]$PauseSync,
    [switch]$Uninstall
)
$ErrorActionPreference = 'Stop'
$installDir = [IO.Path]::GetFullPath((Join-Path $env:LOCALAPPDATA 'CodexUsageSync'))
if ((Test-Path -LiteralPath $installDir) -and
    ((Get-Item -LiteralPath $installDir -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
    throw '采集器目录指向其他位置，请先检查该目录。'
}
$bound = Test-Path -LiteralPath (Join-Path $installDir 'device.json')
$venv = Join-Path $installDir 'venv'
$python = Join-Path $venv 'Scripts\python.exe'
$launcher = Join-Path $installDir 'updater.py'
$collector = Join-Path $installDir 'collector.py'
$pythonw = Join-Path $venv 'Scripts\pythonw.exe'
$taskName = 'CodexUsageSync-' + [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$appProtocol = 'HKCU:\Software\Classes\codex-usage'
$appsKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\CodexUsageSync'
$manager = Join-Path $installDir 'manage.ps1'
$manageCmd = '"{0}\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "{1}"' -f $env:SystemRoot,$manager
$openArgs = ('-I "{0}" open' -f $launcher)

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

function Backup-CollectorShortcuts([string]$DesktopPath, [string]$InstallRoot, [switch]$Remove) {
    if (-not $DesktopPath -or -not (Test-Path -LiteralPath $DesktopPath -PathType Container)) { return }
    if ((Get-Item -LiteralPath $DesktopPath -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) { return }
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
            if (-not (Test-Path -LiteralPath $source -PathType Leaf) -or (-not $Remove -and (Test-Path -LiteralPath $destination))) { continue }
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
            if ($Remove) { [IO.File]::Delete($source); continue }
            $folder = [IO.Directory]::CreateDirectory($backup)
            if ($folder.Attributes -band [IO.FileAttributes]::ReparsePoint) { continue }
            # File.Move never overwrites a previous backup.
            [IO.File]::Move($source, $destination)
        } catch { Write-Verbose '保留无法迁移的快捷方式。' }
    }
}

function Get-CollectorTask {
    $task = Get-ScheduledTask -TaskName $taskName -TaskPath '\' -ErrorAction SilentlyContinue -ErrorVariable queryErrors
    foreach ($problem in $queryErrors) {
        if ($problem.CategoryInfo.Category -ne 'ObjectNotFound') { throw $problem }
    }
    if ($null -eq $task) { return }
    # v1 called collector.py directly. Never disable a different same-name task.
    $expected = @(('"{0}" sync' -f $collector), ('-I "{0}" sync' -f $launcher))
    if (@($task.Actions).Count -ne 1 -or $task.Actions[0].Execute -ne $pythonw -or
        $task.Actions[0].Arguments -cnotin $expected) {
        throw '同名计划任务不属于此采集器，已保留原任务。'
    }
    return $task
}

function Test-CollectorPaused($Task) {
    return (-not $Task -or $Task.State -eq 'Disabled' -or $Task.Settings.Enabled -eq $false)
}

function Suspend-CollectorSync {
    $task = Get-CollectorTask
    if (-not (Test-CollectorPaused $task)) {
        Disable-ScheduledTask -TaskName $taskName -TaskPath '\' | Out-Null
    }
    # Let an in-flight upload finish. The task stays disabled across logins.
    Write-Host '定时同步已暂停。'
    if ($task.State -eq 'Running') { Write-Host '正在上传的这一轮会正常结束。' }
}

function Remove-CollectorDirectory([string]$Name) {
    $dir = [IO.Path]::GetFullPath((Join-Path $installDir $Name))
    if ([IO.Path]::GetDirectoryName($dir) -ne $installDir -or $Name -notin @('collector-updates','venv','__pycache__')) {
        throw '目录不属于采集器。'
    }
    if (-not [IO.Directory]::Exists($dir)) { return }
    # PowerShell 5.1 may follow junctions on recursive deletion.
    $pending = New-Object 'System.Collections.Generic.Stack[string]'
    $pending.Push($dir)
    while ($pending.Count) {
        $path = $pending.Pop()
        if ([IO.File]::GetAttributes($path) -band [IO.FileAttributes]::ReparsePoint) {
            Write-Host "目录含链接，已保留 $dir"
            return
        }
        foreach ($child in [IO.Directory]::EnumerateDirectories($path)) { $pending.Push($child) }
    }
    [IO.Directory]::Delete($dir,$true)
}

function Uninstall-Collector {
    Write-Host '卸载会清除这台电脑的绑定、待上传记录、日志和采集器。看板历史和 Codex 文件会保留。'
    if ((Read-Host '确认卸载？输入 Y 继续，回车取消').Trim() -ne 'Y') { Write-Host '已取消。'; return }
    Suspend-CollectorSync
    $task = Get-CollectorTask
    if ($task) {
        if ($task.State -eq 'Running') { throw '同步尚未结束，已暂停后续任务。请稍后再选 6。' }
        Unregister-ScheduledTask -TaskName $taskName -TaskPath '\' -Confirm:$false
    }
    # A manual sync can also be running outside the scheduled task.
    foreach ($name in @('runtime.lock','sync.lock')) {
        $file = Join-Path $installDir $name
        if ([IO.File]::Exists($file)) {
            try { [IO.File]::Open($file,'Open','ReadWrite','None').Dispose() }
            catch { throw '安装或同步尚未结束。请稍后再选 6。' }
        }
    }
    $handler = "$appProtocol\shell\open\command"
    if (Test-Path -LiteralPath $handler) {
        $commands = @(('"{0}" "{1}" open' -f $pythonw,$collector), ('"{0}" {1}' -f $pythonw,$openArgs))
        if ((Get-Item -LiteralPath $handler).GetValue('') -cin $commands) {
            Remove-Item -LiteralPath $appProtocol -Recurse -Force
        }
    }
    $backup = Join-Path $installDir 'previous-shortcuts'
    Backup-CollectorShortcuts ([Environment]::GetFolderPath([Environment+SpecialFolder]::DesktopDirectory)) $installDir -Remove
    Backup-CollectorShortcuts $backup $installDir -Remove
    if ([IO.Directory]::Exists($backup) -and -not ([IO.File]::GetAttributes($backup) -band [IO.FileAttributes]::ReparsePoint)) {
        try { [IO.Directory]::Delete($backup) } catch [IO.IOException] {}
    }
    foreach ($name in @('collector-updates','__pycache__','venv')) { Remove-CollectorDirectory $name }
    if (Test-Path -LiteralPath $installDir -PathType Container) {
        $files = @('device.json','device.new','enrollment.pending','enrollment.new','collector.py','updater.py',
                   'runtime.lock','sync.lock','显示登录码.cmd')
        foreach ($file in Get-ChildItem -LiteralPath $installDir -File -Force) {
            if ($file.Name -in $files -or $file.Name -match '^(queue(-v2-[a-f0-9]{64})?\.sqlite3(-wal|-shm|-journal)?|sync\.log(\.\d+)?)$') {
                [IO.File]::Delete($file.FullName)
            }
        }
    }
    if ((Test-Path -LiteralPath $appsKey) -and
        (Get-ItemProperty -LiteralPath $appsKey).UninstallString -eq "$manageCmd -Uninstall") {
        Remove-Item -LiteralPath $appsKey -Force
    }
    [IO.File]::Delete($manager)
    if ([IO.Directory]::Exists($installDir)) {
        try { [IO.Directory]::Delete($installDir) }
        catch [IO.IOException] { Write-Host "其他文件已保留在 $installDir" }
    }
    Write-Host '已卸载本机采集器。若要让已登录的浏览器退出，请在看板「设备接入」撤销设备密钥。'
}

$existingTask = Get-CollectorTask
$installed = $bound -or $existingTask -or (Test-Path -LiteralPath $collector -PathType Leaf)
if ($PauseSync) {
    if (-not $installed) { Write-Host '本机没有已安装的采集器。'; exit 0 }
    Suspend-CollectorSync
    Write-Host '本机绑定和用量记录已保留。打开「安装同步」选 1 可恢复。'
    exit 0
}
if ($Uninstall) {
    if ($installed -or $PSCommandPath -eq $manager) { Uninstall-Collector }
    else { Write-Host '未检测到本机采集器。' }
    exit 0
}
if ($ShowMenu -and $installed) {
    $paused = Test-CollectorPaused $existingTask
    if ($paused) { Write-Host '定时同步已暂停。' } else { Write-Host '定时同步已开启。' }
    if ($bound -and -not (Test-Path -LiteralPath $launcher)) { Write-Host '检测到旧版，暂停或卸载无需先升级。' }
    if (-not $bound) { Write-Host '1  继续安装' }
    elseif ($paused) { Write-Host '1  恢复同步' }
    else { Write-Host '1  更新并同步（回车）' }
    if ($bound) {
        Write-Host '2  打开看板'
        Write-Host '3  确认浏览器登录'
        Write-Host '4  显示登录码'
    }
    Write-Host '5  暂停同步，保留绑定'
    Write-Host '6  卸载本机采集器'
    Write-Host '0  退出'
    $choice = (Read-Host '请选择').Trim()
    if ($choice -eq '5') {
        Suspend-CollectorSync
        Write-Host '绑定已保留。下次打开「安装同步」，选 1 恢复。'
        exit 0
    }
    if ($choice -eq '6') { Uninstall-Collector; exit 0 }
    if ($choice -ne '1' -and ($choice -ne '' -or $paused)) {
        $operation = @{'2'='open';'3'='approve';'4'='login-code'}[$choice]
        if (-not $bound -or -not $operation) { Write-Host '已取消。'; exit 0 }
        $entry = if (Test-Path -LiteralPath $launcher) { $launcher } else { $collector }
        & $python -I $entry $operation
        exit $LASTEXITCODE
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
Initialize-CollectorRuntime $installDir
if ($PSScriptRoot -ne $installDir) {
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'collector.py') -Destination $collector -Force
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'updater.py') -Destination $launcher -Force
    Copy-Item -LiteralPath $PSCommandPath -Destination $manager -Force
}
if (-not $bound) {
    $params = @('pair','--server',$Server,'--codex-home',$CodexHome,'--history-days',$HistoryDays)
    if ($IncludeUnscoped) { Write-Host '仅统计已确认属于共用账号的记录。' }
    & $python -I $launcher @params
    if ($LASTEXITCODE) { throw '绑定尚未完成，请按上方提示重新运行安装同步。' }
}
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
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger @($repeat,$logon) -Settings $settings -Principal $principal -Force | Out-Null
New-Item -Path $appsKey -Force | Out-Null
$appFields = @{ DisplayName='Codex 额度同步'; ModifyPath="$manageCmd -ShowMenu"; UninstallString="$manageCmd -Uninstall" }
foreach ($field in $appFields.Keys) {
    New-ItemProperty -LiteralPath $appsKey -Name $field -Value $appFields[$field] -PropertyType String -Force | Out-Null
}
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
Write-Host '同步完成。双击「关闭同步」可暂停。打开「安装同步」，选 2 打开看板，选 6 卸载。'
