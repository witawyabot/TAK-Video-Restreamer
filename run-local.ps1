<#
.SYNOPSIS
    Run TAK Video Restreamer locally without Docker, using the same settings as the container.
.DESCRIPTION
    - Downloads mediamtx Windows binary if not present
    - Writes the MediaMTX settings from mediaMTX.yml (utils/mediamtx_runtime.py)
    - Sets all environment variables from docker-compose.yml
    - Generates a self-signed cert if data/certs is empty
    - Starts MediaMTX in background, Flask app in foreground
    - Cleans up both on Ctrl+C
.NOTES
    Run from the tak-video-restreamer project root.
    Requires: Python venv at .\venv_media\  (run `pip install -r requirements.txt` first if needed)
#>

$ErrorActionPreference = "Stop"

# ─── Paths ────────────────────────────────────────────────────────────────────
$ScriptDir     = Split-Path -Parent $MyInvocation.MyCommand.Path
$VenvPython    = Join-Path $ScriptDir "venv_media\Scripts\python.exe"
$MediamtxExe   = Join-Path $ScriptDir "mediamtx-local\mediamtx.exe"
$FfmpegExe     = Join-Path $ScriptDir "ffmpeg-local\ffmpeg.exe"
$ConfigSrc     = Join-Path $ScriptDir "mediaMTX.yml"
$ConfigLocal   = Join-Path $ScriptDir "mediamtx-local\mediamtx.yml"
$DataDir       = Join-Path $ScriptDir "data"
$StreamsDir    = Join-Path $DataDir "streams"
$LogsDir       = Join-Path $DataDir "logs"
$HlsDir        = Join-Path $DataDir "hls"
$CertsDir      = Join-Path $DataDir "certs"

# ─── Env vars (mirrors docker-compose.yml) ─────────────────────────────────
$env:PORT                = "3000"
# 127.0.0.1, not "localhost": on Windows "localhost" tries IPv6 first and every
# new connection to MediaMTX (IPv4 only) then stalls ~2 s before falling back.
$env:MEDIAMTX_API_URL    = "http://127.0.0.1:8889"
$env:MEDIAMTX_HLS_URL    = "http://127.0.0.1:8888"
# Threaded web server: one slow request no longer freezes every other page and
# the live-update connection (eventlet needs monkey-patching, which Windows runs lack).
$env:SOCKETIO_ASYNC_MODE = "threading"
$env:PYTHONUNBUFFERED    = "1"
$env:PYTHONIOENCODING    = "utf-8"   # app logs emoji; the Windows console's cp1252 can't encode them
$env:PYTHONUTF8          = "1"       # ...and its log file handler opens files without an encoding
$env:STREAMS_DIR         = $StreamsDir
$env:DATA_DIR            = $DataDir
$env:HLS_OUTPUT_DIR      = $HlsDir
$env:ACTIVE_CERTS_DIR    = $CertsDir
$env:ADMIN_USERNAME      = "admin"
$env:ADMIN_PASSWORD      = "changeme"
# Passwords, keys and recordings: only this Windows account, Administrators and the system
New-Item -ItemType Directory -Path $DataDir -Force | Out-Null
try {
    Get-ChildItem $DataDir -ErrorAction Stop | Out-Null
} catch {
    Write-Error "The data folder belongs to another Windows account. Sign in to Windows with that account, or ask an administrator for access to $DataDir"
}
function Protect-Path($Path) {
    try {
        $isDir = Test-Path $Path -PathType Container
        $acl = if ($isDir) { New-Object Security.AccessControl.DirectorySecurity } else { New-Object Security.AccessControl.FileSecurity }
        $acl.SetAccessRuleProtection($true, $false)
        $inherit = if ($isDir) { 'ContainerInherit,ObjectInherit' } else { 'None' }
        foreach ($sid in [Security.Principal.WindowsIdentity]::GetCurrent().User.Value, 'S-1-5-32-544', 'S-1-5-18') {
            $who = New-Object Security.Principal.SecurityIdentifier $sid
            $acl.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($who, 'FullControl', $inherit, 'None', 'Allow')))
        }
        if ($isDir) { [IO.Directory]::SetAccessControl($Path, $acl) } else { [IO.File]::SetAccessControl($Path, $acl) }
    } catch { Write-Host "Could not limit access to ${Path}: $_" -ForegroundColor Yellow }
}
Protect-Path $DataDir
# Signs the login cookies. Random and kept per computer, so copies of this folder
# made with make-windows-package.ps1 never share a key.
$SecretFile = Join-Path $DataDir "secret_key"
if (-not ((Test-Path $SecretFile) -and (Get-Item $SecretFile).Length -ge 32)) {
    New-Item -ItemType Directory -Path $DataDir -Force | Out-Null
    $keyBytes = New-Object byte[] 32
    [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($keyBytes)
    [IO.File]::WriteAllText($SecretFile, ([BitConverter]::ToString($keyBytes) -replace "-", "").ToLower())
}
$env:SECRET_KEY          = [IO.File]::ReadAllText($SecretFile).Trim()
$env:LOGS_DIR            = $LogsDir
$env:FFMPEG_LOG_DIR      = Join-Path $LogsDir "ffmpeg"
$env:MEDIAMTX_RTSP_URL   = "rtsp://127.0.0.1:8554"

# ─── One instance only ───────────────────────────────────────────────────────
# Only processes started from THIS folder are considered "ours".
function Get-OurProcesses {
    $rootLike = "$ScriptDir\*"
    Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        ($_.ExecutablePath -and $_.ExecutablePath -like $rootLike) -and
        ($_.Name -in @('mediamtx.exe', 'python.exe', 'pythonw.exe', 'ffmpeg.exe', 'ffprobe.exe'))
    }
}
$webBusy = Get-NetTCPConnection -State Listen -LocalPort ([int]$env:PORT) -ErrorAction SilentlyContinue
if ($webBusy) {
    $owner = Get-CimInstance Win32_Process -Filter "ProcessId=$($webBusy[0].OwningProcess)" -ErrorAction SilentlyContinue
    if ($owner -and $owner.ExecutablePath -like "$ScriptDir\*") {
        Write-Host "TAK Video Restreamer is already running - opening it in your browser." -ForegroundColor Yellow
        Start-Process "https://localhost:$($env:PORT)"
        exit 0
    }
    Write-Error "Port $($env:PORT) is already used by another program ($($owner.Name)). Close it and try again."
}
# Leftovers from a run that was closed abruptly (e.g. MediaMTX still holding its ports)
$orphans = @(Get-OurProcesses)
if ($orphans.Count) {
    Write-Host "Cleaning up $($orphans.Count) leftover process(es) from a previous run..." -ForegroundColor Yellow
    foreach ($o in $orphans) { Stop-Process -Id $o.ProcessId -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Milliseconds 800
}

# ─── Offline / portable bundle ───────────────────────────────────────────────
# python-local\  = self-contained Python 3.11 (no system install needed)
# wheels\        = every package from requirements.txt (pip --no-index)
# openssl-local\ = portable OpenSSL for the TLS settings page
$PythonLocal  = Join-Path $ScriptDir "python-local"
$WheelsDir    = Join-Path $ScriptDir "wheels"
$OpenSSLLocal = Join-Path $ScriptDir "openssl-local"
$VenvDir      = Join-Path $ScriptDir "venv_media"

if (Test-Path (Join-Path $PythonLocal "python.exe")) {
    if ((-not (Test-Path $VenvPython)) -and (Test-Path $WheelsDir)) {
        Write-Host "Creating venv from bundled Python + wheels (offline)..." -ForegroundColor Cyan
        & (Join-Path $PythonLocal "python.exe") -m venv $VenvDir
        & $VenvPython -m pip install --no-index --find-links $WheelsDir -r (Join-Path $ScriptDir "requirements.txt") --disable-pip-version-check -q
    }
    if (Test-Path $VenvDir) {
        # A venv stores the absolute path of its base Python. Re-point it at the bundled
        # copy on every start so the folder still works after being moved or copied.
        $venvCfg = "home = $PythonLocal`r`ninclude-system-site-packages = false`r`nversion = 3.11.9`r`n"
        [IO.File]::WriteAllText((Join-Path $VenvDir "pyvenv.cfg"), $venvCfg, (New-Object System.Text.UTF8Encoding $false))
    }
}

$opensslBin = Join-Path $OpenSSLLocal "bin"
if (Test-Path (Join-Path $opensslBin "openssl.exe")) {
    $env:PATH            = "$opensslBin;$env:PATH"
    $env:OPENSSL_CONF    = Join-Path $OpenSSLLocal "ssl\openssl.cnf"
    $env:OPENSSL_MODULES = Join-Path $OpenSSLLocal "lib\ossl-modules"
}

# ─── Sanity checks ────────────────────────────────────────────────────────────
if (-not (Test-Path $VenvPython)) {
    Write-Error "Python venv not found at $VenvPython`nRun: python -m venv venv_media && venv_media\Scripts\pip install -r requirements.txt"
}

if (-not (Test-Path $ConfigSrc)) {
    Write-Error "mediaMTX.yml not found at $ConfigSrc"
}

# Ensure ffmpeg-local dir exists
if (-not (Test-Path (Split-Path $FfmpegExe))) {
    New-Item -ItemType Directory -Path (Split-Path $FfmpegExe) -Force | Out-Null
}

# ─── Download ffmpeg Windows binary if missing ───────────────────────────────
if (-not (Test-Path $FfmpegExe)) {
    $ffmpegInPath = Get-Command ffmpeg -ErrorAction SilentlyContinue
    if ($ffmpegInPath) {
        # ffmpeg found in system PATH — copy it so we can add its directory to PATH reliably
        Write-Host "ffmpeg found in system PATH: $($ffmpegInPath.Source)" -ForegroundColor Green
        $FfmpegExe = $ffmpegInPath.Source
    } else {
        Write-Host "Downloading ffmpeg (this may take a minute ~80 MB)..." -ForegroundColor Cyan
        $ffmpegZip = Join-Path $env:TEMP "ffmpeg_windows.zip"
        # BtbN GPL essentials build — ffmpeg.exe, ffprobe.exe, ffplay.exe
        $ffmpegUrl = "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip"
        Invoke-WebRequest -Uri $ffmpegUrl -OutFile $ffmpegZip
        Write-Host "Extracting ffmpeg..." -ForegroundColor Cyan
        Expand-Archive -Path $ffmpegZip -DestinationPath (Join-Path $ScriptDir "ffmpeg-local-tmp") -Force
        # The zip contains a versioned inner folder — find ffmpeg.exe inside it
        $ffmpegBin = Get-ChildItem -Path (Join-Path $ScriptDir "ffmpeg-local-tmp") -Recurse -Filter "ffmpeg.exe" | Select-Object -First 1
        if (-not $ffmpegBin) { Write-Error "Could not find ffmpeg.exe in downloaded archive" }
        Copy-Item $ffmpegBin.FullName (Split-Path $FfmpegExe) -Force
        # Also grab ffprobe.exe (used by codec detection)
        $ffprobeBin = Get-ChildItem -Path (Join-Path $ScriptDir "ffmpeg-local-tmp") -Recurse -Filter "ffprobe.exe" | Select-Object -First 1
        if ($ffprobeBin) { Copy-Item $ffprobeBin.FullName (Split-Path $FfmpegExe) -Force }
        Remove-Item (Join-Path $ScriptDir "ffmpeg-local-tmp") -Recurse -Force
        Remove-Item $ffmpegZip -Force
        Write-Host "ffmpeg downloaded to $(Split-Path $FfmpegExe)" -ForegroundColor Green
    }
}

# Add ffmpeg directory to PATH so the app can find it
$ffmpegDir = Split-Path $FfmpegExe
if ($env:PATH -notlike "*$ffmpegDir*") {
    $env:PATH = "$ffmpegDir;$env:PATH"
    Write-Host "Added ffmpeg to PATH: $ffmpegDir" -ForegroundColor Green
}

# ─── Create data directories ─────────────────────────────────────────────────
foreach ($dir in @($StreamsDir, $LogsDir, $HlsDir, $CertsDir, (Split-Path $MediamtxExe))) {
    if (-not (Test-Path $dir)) {
        New-Item -ItemType Directory -Path $dir -Force | Out-Null
        Write-Host "Created: $dir"
    }
}

# ─── Download mediamtx Windows binary if missing ─────────────────────────────
if (-not (Test-Path $MediamtxExe)) {
    # The version this program was tested with, checked against its published SHA-256
    $version = "v1.19.2"
    $sha256  = "53028b551afcc8d9ddbd56eb8406d5b31e395e5505d52e28347f211696be9345"
    $zipPath = Join-Path $env:TEMP "mediamtx_windows.zip"
    Write-Host "Downloading mediamtx $version..." -ForegroundColor Cyan
    Invoke-WebRequest -Uri "https://github.com/bluenviron/mediamtx/releases/download/$version/mediamtx_${version}_windows_amd64.zip" -OutFile $zipPath -UseBasicParsing
    if ((Get-FileHash $zipPath -Algorithm SHA256).Hash -ne $sha256) {
        Remove-Item $zipPath
        Write-Error "The mediamtx download is not the expected file (wrong checksum). Nothing was installed. Try again later."
    }
    Expand-Archive -Path $zipPath -DestinationPath (Split-Path $MediamtxExe) -Force
    Remove-Item $zipPath
    Write-Host "Downloaded mediamtx $version to $(Split-Path $MediamtxExe)" -ForegroundColor Green
}

# ─── Generate self-signed cert if missing (enables RTSPS) ────────────────────
$CertFile = Join-Path $CertsDir "server.crt"
$KeyFile  = Join-Path $CertsDir "server.key"
if ((-not (Test-Path $CertFile)) -or (-not (Test-Path $KeyFile))) {
    $openssl = Get-Command openssl -ErrorAction SilentlyContinue
    if ($openssl) {
        Write-Host "Generating self-signed certificate..." -ForegroundColor Cyan
        $ErrorActionPreference = "Continue"   # openssl progress on stderr is not an error
        & openssl req -x509 -newkey rsa:2048 -keyout $KeyFile -out $CertFile -days 3650 -nodes -subj "/CN=tak-video-restreamer" 2>$null
        $ErrorActionPreference = "Stop"
        Write-Host "Certificate generated." -ForegroundColor Green
    } else {
        Write-Host "openssl not found - skipping cert generation. RTSPS will not work." -ForegroundColor Yellow
    }
}

# ─── Runtime copy of mediaMTX.yml ────────────────────────────────────────────
# Local folders, control API on this computer only, conversions, SRT passphrase
$ErrorActionPreference = "Continue"
& $VenvPython (Join-Path $ScriptDir "utils\mediamtx_runtime.py") $ConfigSrc $ConfigLocal
$ErrorActionPreference = "Stop"
if ($LASTEXITCODE -ne 0) { Write-Error "Could not prepare the MediaMTX settings from $ConfigSrc" }
Protect-Path $ConfigLocal          # may hold the SRT passphrase
Write-Host "Config written: $ConfigLocal" -ForegroundColor Green

# ─── Start MediaMTX ──────────────────────────────────────────────────────────
Write-Host ""
Write-Host "Starting MediaMTX..." -ForegroundColor Cyan
$mtxProc = Start-Process -FilePath $MediamtxExe -ArgumentList "`"$ConfigLocal`"" `
    -NoNewWindow -PassThru

# Wait until its API answers (usually well under a second) instead of a fixed delay
for ($i = 0; $i -lt 40; $i++) {
    if ($mtxProc.HasExited) { break }
    try { Invoke-RestMethod "$($env:MEDIAMTX_API_URL)/v3/paths/list" -TimeoutSec 1 | Out-Null; break } catch { Start-Sleep -Milliseconds 250 }
}
if ($mtxProc.HasExited) {
    Write-Error "MediaMTX exited immediately - another program may be using its ports (8554, 8888, 8889, 8890, 1935). Check $ConfigLocal and the log above."
}
Write-Host "MediaMTX running (PID $($mtxProc.Id))" -ForegroundColor Green

# ─── Start Flask / Web UI ────────────────────────────────────────────────────
Write-Host "Starting TAK Video Restreamer Web UI on https://localhost:3000 ..." -ForegroundColor Cyan
Write-Host "Sign in as $($env:ADMIN_USERNAME)" -ForegroundColor Yellow
Write-Host "Press Ctrl+C to stop both processes." -ForegroundColor Gray
Write-Host ""

try {
    & $VenvPython (Join-Path $ScriptDir "main.py")
} finally {
    # ─── Cleanup ─────────────────────────────────────────────────────────────
    Write-Host ""
    Write-Host "Stopping MediaMTX (PID $($mtxProc.Id))..." -ForegroundColor Yellow
    if (-not $mtxProc.HasExited) {
        $mtxProc.Kill()
        $mtxProc.WaitForExit(5000) | Out-Null
    }
    Write-Host "Stopped." -ForegroundColor Green
}
