param(
    [string]$Server,
    [string]$CodexHome = $(if ($env:CODEX_HOME) {$env:CODEX_HOME} else {Join-Path $env:USERPROFILE '.codex'}),
    [ValidateRange(0,90)][int]$HistoryDays = 7,
    [switch]$IncludeUnscoped
)
$ErrorActionPreference = 'Stop'
$installDir = Join-Path $env:LOCALAPPDATA 'CodexUsageSync'
$bound = Test-Path -LiteralPath (Join-Path $installDir 'device.json')
if (-not $bound -and -not $Server) {
    $addressFile = Join-Path $PSScriptRoot 'server-url.txt'
    if (-not (Test-Path -LiteralPath $addressFile)) {
        throw '从看板下载配置好的安装包，或用 install.ps1 -Server 指定看板的 HTTPS 地址。'
    }
    $Server = (Get-Content -Raw -Encoding UTF8 -LiteralPath $addressFile).Trim()
    if (-not $Server) { throw '安装包缺少看板地址。' }
}
New-Item -Type Directory -Force $installDir | Out-Null
$basePython = $null
if (Get-Command py -ErrorAction SilentlyContinue) {
    $basePython = (& py -3 -c "import sys; print(sys.executable) if sys.version_info >= (3,10) else None")
}
if (-not $basePython -and (Get-Command python -ErrorAction SilentlyContinue)) {
    $basePython = (& python -c "import sys; print(sys.executable) if sys.version_info >= (3,10) else None")
}
if (-not $basePython) { throw '请先安装 Python 3.10 或更新版本（推荐 3.14），然后再运行安装同步。' }
$venv = Join-Path $installDir 'venv'
$python = Join-Path $venv 'Scripts/python.exe'
if (-not (Test-Path -LiteralPath $python)) {
    & $basePython -m venv $venv
    if ($LASTEXITCODE) { throw 'Could not create a Python environment.' }
}
$needsZstd = & $python -c 'import sys; print(int(sys.version_info < (3,14)))'
if ($needsZstd -eq '1') {
    & $python -m pip install --disable-pip-version-check --only-binary=:all: 'zstandard>=0.23,<1'
    if ($LASTEXITCODE) { throw 'Could not install Zstandard support; check your network and retry.' }
}
$collector = Join-Path $installDir 'collector.py'
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'collector.py') -Destination $collector -Force
if (-not $bound) {
    $params = @('pair','--server',$Server,'--codex-home',$CodexHome,'--history-days',$HistoryDays)
    if ($IncludeUnscoped) { $params += '--include-unscoped' }
    & $python $collector @params
    if ($LASTEXITCODE) { throw '绑定尚未完成，请按上方提示重新运行安装同步。' }
}
$pythonw = Join-Path $venv 'Scripts/pythonw.exe'
$openArgs = ('"{0}" open' -f $collector)
$appProtocol = 'HKCU:\Software\Classes\codex-usage'
New-Item -Path $appProtocol -Force | Out-Null
Set-Item -LiteralPath $appProtocol -Value 'URL:Codex quota dashboard'
New-ItemProperty -LiteralPath $appProtocol -Name 'URL Protocol' -Value '' -PropertyType String -Force | Out-Null
$handler = New-Item -Path "$appProtocol\shell\open\command" -Force
# The browser may request only the preconfigured dashboard. Deliberately omit %1.
Set-Item -LiteralPath $handler.PSPath -Value ('"{0}" {1}' -f $pythonw,$openArgs)
$desktop = [Environment]::GetFolderPath([Environment+SpecialFolder]::DesktopDirectory)
if ($desktop -and (Test-Path -LiteralPath $desktop)) {
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut((Join-Path $desktop 'Codex 额度看板.lnk'))
    $shortcut.TargetPath = $pythonw
    $shortcut.Arguments = $openArgs
    $shortcut.WorkingDirectory = $installDir
    $shortcut.Description = '使用当前已配对设备打开 Codex 额度看板'
    $shortcut.Save()
    $approveShortcut = $shell.CreateShortcut((Join-Path $desktop '确认看板登录.lnk'))
    $approveShortcut.TargetPath = $pythonw
    $approveShortcut.Arguments = ('"{0}" approve' -f $collector)
    $approveShortcut.WorkingDirectory = $installDir
    $approveShortcut.Description = '确认刚刚从看板复制的浏览器登录请求'
    $approveShortcut.Save()
}
$action = New-ScheduledTaskAction -Execute $pythonw -Argument ('"{0}" sync' -f $collector)
$repeat = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(15) -RepetitionInterval (New-TimeSpan -Minutes 15)
$logon = New-ScheduledTaskTrigger -AtLogOn -User ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name)
$principal = New-ScheduledTaskPrincipal -UserId ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 30)
$taskName = 'CodexUsageSync-' + [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger @($repeat,$logon) -Settings $settings -Principal $principal -Force | Out-Null
Write-Host '已设置每 15 分钟同步。正在上传首次用量……'
& $python $collector sync
if ($LASTEXITCODE) { throw "首次同步尚未成功，定时任务会重试。日志在 $installDir\sync.log" }
Write-Host '首次同步完成。双击桌面上的「Codex 额度看板」即可查看。'
