<#
.SYNOPSIS
    Runs TAK Video Restreamer in the background with a system-tray icon instead of a console window.
.DESCRIPTION
    Starts run-local.ps1 hidden (MediaMTX + web UI), shows a tray icon with
    Open / Logs / Restart / Exit, and opens the web UI once it is reachable.
    Only one copy can run: launching again just opens the web UI.
    If the restreamer stops unexpectedly it is restarted automatically.
    Console output goes to data\logs\console.log and data\logs\console.err.log.
.PARAMETER NoBrowser
    Do not open the web UI automatically after start.
.PARAMETER Stop
    Stop a running background instance (and anything it left behind) and exit.
#>
param([switch]$NoBrowser, [switch]$Stop)

$ErrorActionPreference = 'Stop'
$Root    = Split-Path -Parent $MyInvocation.MyCommand.Path
$LogsDir = Join-Path $Root 'data\logs'
$PidFile = Join-Path $Root 'data\restreamer-tray.pid'
$OutLog  = Join-Path $LogsDir 'console.log'
$ErrLog  = Join-Path $LogsDir 'console.err.log'
$Url     = 'https://localhost:3000'
$Port    = 3000
# The web page opens on this computer's VPN address when it has one, so the
# addresses it shows (and copies) are the ones upstream servers can reach.
# Set TAK_VPN_SUBNET to change it, e.g. "100.64.0.0/10".
$VpnSubnet = if ($env:TAK_VPN_SUBNET) { $env:TAK_VPN_SUBNET } else { '100.96.0.0/16' }
# Named per folder, so two separate copies of the app don't block each other
$MutexName = 'Local\TakVideoRestreamer-' + ([BitConverter]::ToString(
    [Security.Cryptography.SHA1]::Create().ComputeHash([Text.Encoding]::UTF8.GetBytes($Root.ToLower()))
) -replace '-', '').Substring(0, 16)

function Stop-Tree([int]$ProcessId) {
    # /T takes the whole tree: powershell -> mediamtx, python -> ffmpeg
    # taskkill warns on stderr about processes already gone; under
    # ErrorActionPreference=Stop, Windows PowerShell would treat that as fatal
    # and skip the rest of the shutdown, so relax it just for this call.
    $ErrorActionPreference = 'Continue'
    & cmd.exe /c "taskkill /PID $ProcessId /T /F >nul 2>&1"
}

function Stop-Leftovers {
    # Anything still running from this folder's programs (e.g. after a crash)
    Get-CimInstance Win32_Process -ErrorAction SilentlyContinue |
        Where-Object { $_.ExecutablePath -and $_.ExecutablePath -like "$Root\*" -and
                       $_.Name -in @('mediamtx.exe', 'python.exe', 'pythonw.exe', 'ffmpeg.exe', 'ffprobe.exe') } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
}

function Test-Port([string]$Address = '127.0.0.1') {
    $c = New-Object Net.Sockets.TcpClient
    try {
        $ar = $c.BeginConnect($Address, $Port, $null, $null)
        return ($ar.AsyncWaitHandle.WaitOne(300) -and $c.Connected)
    } catch { return $false } finally { $c.Close() }
}

function Test-InSubnet([string]$Ip, [string]$Cidr) {
    try {
        $net, $bits = $Cidr.Split('/')
        $mask = if ([int]$bits -eq 0) { 0 } else { [uint32]([math]::Pow(2, 32) - [math]::Pow(2, 32 - [int]$bits)) }
        $toInt = { param($a) $b = ([Net.IPAddress]::Parse($a)).GetAddressBytes(); [Array]::Reverse($b); [BitConverter]::ToUInt32($b, 0) }
        return (((& $toInt $Ip) -band $mask) -eq ((& $toInt $net) -band $mask))
    } catch { return $false }
}

function Get-WebUiUrl {
    # Prefer the VPN address (if this PC has one and the app answers on it), else localhost
    $vpnIps = Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Where-Object { $_.AddressState -eq 'Preferred' -and (Test-InSubnet $_.IPAddress $VpnSubnet) } |
        Select-Object -ExpandProperty IPAddress
    foreach ($ip in $vpnIps) {
        if (Test-Port $ip) { return "https://${ip}:$Port" }
    }
    return $Url
}

function Open-WebUi { Start-Process (Get-WebUiUrl) }

# --- -Stop: kill a running instance -------------------------------------------
if ($Stop) {
    $selfPid = $PID
    # The tray host(s) for this folder - by pid file and by command line
    $hosts = @()
    if (Test-Path $PidFile) {
        # Only trust the pid file if that pid is still this folder's tray (pids get reused)
        $filePid = [int](Get-Content $PidFile -ErrorAction SilentlyContinue)
        $p = Get-CimInstance Win32_Process -Filter "ProcessId=$filePid" -ErrorAction SilentlyContinue
        if ($p -and $p.CommandLine -like "*$Root\tray.ps1*") { $hosts += $filePid }
    }
    $hosts += Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.ProcessId -ne $selfPid -and $_.CommandLine -and
                       ($_.CommandLine -like "*$Root\tray.ps1*" -or $_.CommandLine -like "*$Root\run-local.ps1*") -and
                       $_.CommandLine -notlike '*-Stop*' } |
        ForEach-Object { $_.ProcessId }
    foreach ($h in ($hosts | Select-Object -Unique)) { if ($h -and $h -ne $selfPid) { Stop-Tree $h } }
    Start-Sleep -Milliseconds 500
    Stop-Leftovers
    Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
    exit 0
}

# --- Single instance: a second launch just opens the web UI -------------------
$mutex = [Threading.Mutex]::new($false, $MutexName)
try { $owned = $mutex.WaitOne(0) } catch [Threading.AbandonedMutexException] { $owned = $true }
if (-not $owned) {
    # Already running (or starting) - just bring up the web UI
    for ($i = 0; $i -lt 60 -and -not (Test-Port); $i++) { Start-Sleep -Milliseconds 500 }
    Open-WebUi
    exit 0
}

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
New-Item -ItemType Directory -Force $LogsDir | Out-Null
Set-Content -Path $PidFile -Value $PID -Encoding ASCII

$script:proc        = $null
$script:announced   = $false
$script:stopping    = $false
$script:restarts    = @()      # times of automatic restarts, to stop a crash loop
$script:openBrowser = -not $NoBrowser

function Start-Restreamer {
    $script:announced = $false
    $psArgs = "-NoProfile -ExecutionPolicy Bypass -File `"$(Join-Path $Root 'run-local.ps1')`""
    $script:proc = Start-Process powershell.exe -ArgumentList $psArgs -WorkingDirectory $Root `
        -WindowStyle Hidden -PassThru -RedirectStandardOutput $OutLog -RedirectStandardError $ErrLog
}

function Stop-Restreamer {
    if ($script:proc -and -not $script:proc.HasExited) { Stop-Tree $script:proc.Id }
    $script:proc = $null
    Stop-Leftovers
}

# --- Tray icon ----------------------------------------------------------------
$icon = [Drawing.SystemIcons]::Application
try {
    $src = [Drawing.Image]::FromFile((Join-Path $Root 'web\static\tak_video_restreamer_logo.png'))
    $bmp = New-Object Drawing.Bitmap 32, 32
    $g = [Drawing.Graphics]::FromImage($bmp)
    $g.InterpolationMode = 'HighQualityBicubic'
    $g.DrawImage($src, 0, 0, 32, 32)
    $g.Dispose(); $src.Dispose()
    $icon = [Drawing.Icon]::FromHandle($bmp.GetHicon())
} catch {}

$tray = New-Object Windows.Forms.NotifyIcon
$tray.Icon = $icon
$tray.Text = 'TAK Video Restreamer - starting...'
$tray.Visible = $true

$menu = New-Object Windows.Forms.ContextMenuStrip
$miOpen    = $menu.Items.Add('Open TAK Video Restreamer')
$miOpen.Font = New-Object Drawing.Font($miOpen.Font, [Drawing.FontStyle]::Bold)
$miLogs    = $menu.Items.Add('Show log files')
[void]$menu.Items.Add('-')
$miRestart = $menu.Items.Add('Restart')
$miExit    = $menu.Items.Add('Stop and exit')
$tray.ContextMenuStrip = $menu

$miOpen.add_Click({ Open-WebUi })
$tray.add_DoubleClick({ Open-WebUi })
$miLogs.add_Click({ Start-Process explorer.exe $LogsDir })
$miRestart.add_Click({
    $tray.Text = 'TAK Video Restreamer - restarting...'
    $script:stopping = $true
    Stop-Restreamer
    $script:stopping = $false
    $script:restarts = @()
    Start-Restreamer
})
$miExit.add_Click({
    $script:stopping = $true
    Stop-Restreamer
    $tray.Visible = $false
    [Windows.Forms.Application]::Exit()
})

# --- Watchdog: announce when up, restart if it dies ---------------------------
$timer = New-Object Windows.Forms.Timer
$timer.Interval = 1000
$timer.add_Tick({
    if ($script:stopping -or -not $script:proc) { return }
    if ($script:proc.HasExited) {
        $script:proc = $null
        $now = Get-Date
        $script:restarts = @($script:restarts | Where-Object { ($now - $_).TotalMinutes -lt 5 })
        if ($script:restarts.Count -lt 3) {
            $script:restarts += $now
            $tray.Text = 'TAK Video Restreamer - restarting...'
            Stop-Leftovers
            Start-Restreamer
            return
        }
        $tray.Text = 'TAK Video Restreamer - STOPPED'
        $tray.ShowBalloonTip(15000, 'TAK Video Restreamer stopped',
            'It stopped several times in a row. Right-click this icon > Restart, or Show log files.',
            [Windows.Forms.ToolTipIcon]::Error)
        return
    }
    if (-not $script:announced -and (Test-Port)) {
        $script:announced = $true
        $tray.Text = "TAK Video Restreamer - running"
        if ($script:openBrowser) {
            $script:openBrowser = $false      # only on first start, not after every restart
            Open-WebUi
            $tray.ShowBalloonTip(4000, 'TAK Video Restreamer is running',
                'Double-click this icon to open it. Right-click to stop.', [Windows.Forms.ToolTipIcon]::Info)
        }
    }
})

try {
    Start-Restreamer
    $timer.Start()
    [Windows.Forms.Application]::Run()
} finally {
    $timer.Stop()
    $script:stopping = $true
    Stop-Restreamer
    $tray.Visible = $false
    $tray.Dispose()
    Remove-Item $PidFile -Force -ErrorAction SilentlyContinue
    try { $mutex.ReleaseMutex() } catch {}
}
