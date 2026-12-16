<#
.SYNOPSIS
    One-shot setup for TAK Video Restreamer on Windows (no Docker).

.DESCRIPTION
    Installs / prepares everything run-local.ps1 needs:
      1. Python 3.11            (installed with winget if missing)
      2. Python venv            (.\venv_media) + all packages from requirements.txt
      3. FFmpeg + FFprobe       (.\ffmpeg-local)
      4. MediaMTX v1.19.2       (.\mediamtx-local, same version as the Dockerfile)
      5. OpenSSL                (installed with winget if missing; used by the app's TLS page)
      6. data\ folders + a self-signed TLS cert (enables RTSPS)
      7. Optional: multicast stream entries in mediaMTX.yml (-MulticastStreams)
      8. Optional: Windows Firewall rules (-AddFirewallRules, needs Administrator)
      9. Self-test: starts MediaMTX with the patched config and checks its API

    Safe to re-run: steps that are already done are skipped.

.PARAMETER MulticastStreams
    One or more multicast MPEG-TS feeds to ingest, as  name=group:port[@interface]
    e.g.  -MulticastStreams "uas1=239.1.1.1:5000","uas2=239.1.1.2:5000@Ethernet"
    Replaces the block between "# BEGIN MULTICAST PATHS" / "# END MULTICAST PATHS"
    in mediaMTX.yml. Each feed becomes rtsp://<host>:8554/<name>.

.PARAMETER AddFirewallRules
    Adds inbound Windows Firewall rules (Private/Domain profiles) for MediaMTX
    and the web UI. Must be run from an elevated (Administrator) PowerShell.

.PARAMETER NoInstall
    Never install system software with winget; fail/warn instead.

.EXAMPLE
    .\setup.bat
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\setup.ps1 -MulticastStreams "drone1=239.10.10.1:4001"
#>
[CmdletBinding()]
param(
    [string[]]$MulticastStreams,
    [switch]$AddFirewallRules,
    [switch]$NoInstall,
    [switch]$SkipPython,
    [switch]$SkipFfmpeg,
    [switch]$SkipOpenSSL,
    [switch]$SkipSelfTest
)

$ErrorActionPreference = 'Stop'
$ProgressPreference    = 'SilentlyContinue'   # makes Invoke-WebRequest ~10x faster on PS 5.1
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

# --- Paths / versions --------------------------------------------------------
$Root          = Split-Path -Parent $MyInvocation.MyCommand.Path
$VenvDir       = Join-Path $Root 'venv_media'
$VenvPython    = Join-Path $VenvDir 'Scripts\python.exe'
$Requirements  = Join-Path $Root 'requirements.txt'
$FfmpegDir     = Join-Path $Root 'ffmpeg-local'
$MediamtxDir   = Join-Path $Root 'mediamtx-local'
$MediamtxExe   = Join-Path $MediamtxDir 'mediamtx.exe'
$ConfigSrc     = Join-Path $Root 'mediaMTX.yml'
$DataDir       = Join-Path $Root 'data'
$CertsDir      = Join-Path $DataDir 'certs'
$LogFile       = Join-Path $Root 'setup.log'

$MediamtxVersion = 'v1.19.2'
$PythonWingetId  = 'Python.Python.3.11'
$OpenSSLWingetId = 'ShiningLight.OpenSSL.Light'
$FfmpegUrl       = 'https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip'

$script:Warnings = New-Object System.Collections.Generic.List[string]

# --- Helpers -----------------------------------------------------------------
function Write-Step($n, $msg) { Write-Host ""; Write-Host "[$n] $msg" -ForegroundColor Cyan }
function Write-Ok($msg)       { Write-Host "    OK  $msg" -ForegroundColor Green }
function Write-Info($msg)     { Write-Host "        $msg" -ForegroundColor Gray }
function Write-Warn2($msg)    { Write-Host "    !!  $msg" -ForegroundColor Yellow; $script:Warnings.Add($msg) }

function Update-SessionPath {
    $machine = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    $user    = [Environment]::GetEnvironmentVariable('Path', 'User')
    $env:Path = "$machine;$user"
}

function Test-Admin {
    $id = [Security.Principal.WindowsIdentity]::GetCurrent()
    return (New-Object Security.Principal.WindowsPrincipal $id).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Invoke-Winget([string]$Id, [string]$Scope) {
    if ($NoInstall) { throw "winget install of $Id skipped (-NoInstall)." }
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
        throw "winget is not available. Install 'App Installer' from the Microsoft Store, or install $Id manually."
    }
    $wgArgs = @('install', '--id', $Id, '-e', '--silent', '--accept-package-agreements', '--accept-source-agreements')
    if ($Scope) { $wgArgs += @('--scope', $Scope) }
    Write-Info "winget $($wgArgs -join ' ')"
    & winget @wgArgs
    # 0 = installed, -1978335189 (0x8A15002B) = already installed / no upgrade available
    if ($LASTEXITCODE -ne 0 -and $LASTEXITCODE -ne -1978335189) {
        throw "winget failed to install $Id (exit code $LASTEXITCODE)."
    }
    Update-SessionPath
}

function Find-Python311 {
    # Bundled portable Python (offline use) wins over any system install
    $bundled = Join-Path $Root 'python-local\python.exe'
    if (Test-Path $bundled) { return $bundled }
    if (Get-Command py -ErrorAction SilentlyContinue) {
        try {
            $exe = & py -3.11 -c "import sys; print(sys.executable)" 2>$null
            if ($LASTEXITCODE -eq 0 -and $exe) { return $exe.Trim() }
        } catch {}
    }
    foreach ($p in @("$env:LOCALAPPDATA\Programs\Python\Python311\python.exe",
                     "$env:ProgramFiles\Python311\python.exe")) {
        if (Test-Path $p) { return $p }
    }
    return $null
}

function Find-OpenSSL {
    # Bundled portable OpenSSL (offline use); run-local.ps1 puts it on PATH itself
    $bundled = Join-Path $Root 'openssl-local\bin\openssl.exe'
    if (Test-Path $bundled) {
        $env:OPENSSL_CONF    = Join-Path $Root 'openssl-local\ssl\openssl.cnf'
        $env:OPENSSL_MODULES = Join-Path $Root 'openssl-local\lib\ossl-modules'
        return $bundled
    }
    $cmd = Get-Command openssl -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    foreach ($p in @("$env:ProgramFiles\OpenSSL-Win64\bin\openssl.exe",
                     "$env:ProgramFiles\Git\usr\bin\openssl.exe",
                     "$env:ProgramFiles\Git\mingw64\bin\openssl.exe")) {
        if (Test-Path $p) { return $p }
    }
    return $null
}

function Add-ToUserPath([string]$Dir) {
    $user = [Environment]::GetEnvironmentVariable('Path', 'User')
    if (-not $user) { $user = '' }
    if (($user -split ';') -notcontains $Dir) {
        [Environment]::SetEnvironmentVariable('Path', ($user.TrimEnd(';') + ";$Dir").TrimStart(';'), 'User')
        Write-Info "Added to your user PATH: $Dir"
    }
    if (($env:Path -split ';') -notcontains $Dir) { $env:Path = "$Dir;$env:Path" }
}

# Same path-patching run-local.ps1 does, so the self-test matches real runs.
function Get-LocalConfigText {
    $fwd = { param($p) $p -replace '\\', '/' }
    $c = Get-Content $ConfigSrc -Raw
    $c = $c -replace '/opt/app/streams', (& $fwd (Join-Path $DataDir 'streams'))
    $c = $c -replace '/opt/app/certs',   (& $fwd $CertsDir)
    $c = $c -replace '/opt/app/data',    (& $fwd $DataDir)
    if (-not ((Test-Path (Join-Path $CertsDir 'server.crt')) -and (Test-Path (Join-Path $CertsDir 'server.key')))) {
        # Same fallback as the Docker image: no certs -> RTSPS disabled
        $c = $c -replace '(?m)^rtspEncryption:.*', 'rtspEncryption: "no"'
        $c = $c -replace '(?m)^(rtspServer(Cert|Key):.*)', '# $1 (disabled - no certs)'
    }
    return $c
}

# --- Start -------------------------------------------------------------------
try { Start-Transcript -Path $LogFile -Force | Out-Null } catch {}
Write-Host "TAK Video Restreamer - Windows setup" -ForegroundColor White
Write-Host "Project folder: $Root"
if ($Root -like "*OneDrive*") {
    Write-Warn2 "The project is inside OneDrive. The venv/ffmpeg/mediamtx folders (~500 MB) will sync to the cloud and file locks from syncing can break installs. Consider moving the folder (e.g. C:\tak-video-restreamer)."
}

try {
    # --- 1. Python 3.11 ------------------------------------------------------
    if (-not $SkipPython) {
        Write-Step 1 "Python 3.11"
        $py = Find-Python311
        if (-not $py) {
            Write-Info "Python 3.11 not found - installing with winget (per-user, no admin needed)..."
            Invoke-Winget $PythonWingetId 'user'
            $py = Find-Python311
            if (-not $py) { throw "Python 3.11 was installed but could not be located. Close this window, open a new one and re-run setup." }
        }
        Write-Ok "$py ($(& $py --version 2>&1))"

        # --- 2. venv + requirements ------------------------------------------
        Write-Step 2 "Python virtual environment + packages"
        if (-not (Test-Path $VenvPython)) {
            Write-Info "Creating venv at $VenvDir"
            & $py -m venv $VenvDir
            if ($LASTEXITCODE -ne 0) { throw "Failed to create venv." }
        } else { Write-Info "venv already exists" }

        # A venv records the absolute path of its base Python - keep it pointing at the one we found
        $venvCfg = "home = $(Split-Path $py)`r`ninclude-system-site-packages = false`r`nversion = 3.11.9`r`n"
        [IO.File]::WriteAllText((Join-Path $VenvDir 'pyvenv.cfg'), $venvCfg, (New-Object System.Text.UTF8Encoding $false))

        $WheelsDir = Join-Path $Root 'wheels'
        $pipSrc = @()
        if (Test-Path $WheelsDir) {
            Write-Info "Using the bundled wheels folder (offline, no PyPI access)"
            $pipSrc = @('--no-index', '--find-links', $WheelsDir)
        }
        & $VenvPython -m pip install --upgrade pip @pipSrc --disable-pip-version-check -q
        if ($LASTEXITCODE -ne 0) { throw "pip upgrade failed." }
        Write-Info "Installing requirements.txt (this can take a few minutes)..."
        & $VenvPython -m pip install -r $Requirements @pipSrc --disable-pip-version-check
        if ($LASTEXITCODE -ne 0) { throw "pip install -r requirements.txt failed. See output above." }

        & $VenvPython -c "import flask, flask_socketio, flask_cors, flask_login, flask_limiter, eventlet, requests, klvdata, gunicorn; print('imports ok')"
        if ($LASTEXITCODE -ne 0) { throw "Installed packages failed to import." }
        Write-Ok "All Python packages installed and importable"
    }

    # --- 3. FFmpeg -----------------------------------------------------------
    if (-not $SkipFfmpeg) {
        Write-Step 3 "FFmpeg + FFprobe"
        $ffmpegExe = Join-Path $FfmpegDir 'ffmpeg.exe'
        if (-not (Test-Path $ffmpegExe)) {
            New-Item -ItemType Directory -Force $FfmpegDir | Out-Null
            $tmp = Join-Path $env:TEMP ("ffmpeg_" + [guid]::NewGuid().ToString('N'))
            New-Item -ItemType Directory -Force $tmp | Out-Null
            try {
                Write-Info "Downloading FFmpeg (~200 MB)..."
                Invoke-WebRequest -Uri $FfmpegUrl -OutFile (Join-Path $tmp 'ffmpeg.zip') -UseBasicParsing
                Write-Info "Extracting..."
                Expand-Archive -Path (Join-Path $tmp 'ffmpeg.zip') -DestinationPath (Join-Path $tmp 'x') -Force
                foreach ($name in 'ffmpeg.exe', 'ffprobe.exe') {
                    $f = Get-ChildItem (Join-Path $tmp 'x') -Recurse -Filter $name | Select-Object -First 1
                    if (-not $f) { throw "$name not found in the FFmpeg download." }
                    Copy-Item $f.FullName $FfmpegDir -Force
                }
            } finally { Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue }
        } else { Write-Info "ffmpeg-local already present" }
        $v = (& $ffmpegExe -hide_banner -version | Select-Object -First 1)
        Write-Ok $v
    }

    # --- 4. MediaMTX ---------------------------------------------------------
    Write-Step 4 "MediaMTX $MediamtxVersion"
    if (-not (Test-Path $MediamtxExe)) {
        New-Item -ItemType Directory -Force $MediamtxDir | Out-Null
        $zip = Join-Path $env:TEMP "mediamtx_$MediamtxVersion.zip"
        $url = "https://github.com/bluenviron/mediamtx/releases/download/$MediamtxVersion/mediamtx_${MediamtxVersion}_windows_amd64.zip"
        Write-Info "Downloading $url"
        Invoke-WebRequest -Uri $url -OutFile $zip -UseBasicParsing
        if ((Get-FileHash $zip -Algorithm SHA256).Hash -ne '53028b551afcc8d9ddbd56eb8406d5b31e395e5505d52e28347f211696be9345') {
            Remove-Item $zip -Force
            throw "The MediaMTX download is not the expected file (wrong checksum). Nothing was installed."
        }
        Expand-Archive -Path $zip -DestinationPath $MediamtxDir -Force
        Remove-Item $zip -Force
        # The release ships its own sample mediamtx.yml; run-local.ps1 overwrites it
        # with a patched copy of the project's mediaMTX.yml on every start.
    } else { Write-Info "mediamtx-local already present" }
    $mv = (& $MediamtxExe --version 2>&1 | Select-Object -First 1)
    if ("$mv" -notmatch [regex]::Escape($MediamtxVersion)) {
        Write-Warn2 "mediamtx-local contains '$mv' (expected $MediamtxVersion). Delete the mediamtx-local folder and re-run to get the tested version."
    }
    Write-Ok "mediamtx $mv"

    # --- 5. OpenSSL ----------------------------------------------------------
    if (-not $SkipOpenSSL) {
        Write-Step 5 "OpenSSL (used for TLS certs / the app's TLS settings page)"
        $ossl = Find-OpenSSL
        if (-not $ossl) {
            try {
                Write-Info "OpenSSL not found - installing with winget (a UAC prompt may appear)..."
                Invoke-Winget $OpenSSLWingetId $null
                $ossl = Find-OpenSSL
            } catch { Write-Warn2 "OpenSSL install failed: $($_.Exception.Message)" }
        }
        if ($ossl) {
            if ($ossl -notlike "$Root*") { Add-ToUserPath (Split-Path $ossl) }
            Write-Ok "$ossl"
        } else {
            Write-Warn2 "OpenSSL is not available. Streaming works, but the app's TLS/certificate page will not. Install it with: winget install $OpenSSLWingetId"
        }
    }

    # --- 6. data folders + TLS cert ------------------------------------------
    Write-Step 6 "Data folders and TLS certificate"
    foreach ($d in 'streams', 'logs', 'logs\ffmpeg', 'hls', 'certs') {
        New-Item -ItemType Directory -Force (Join-Path $DataDir $d) | Out-Null
    }
    $crt = Join-Path $CertsDir 'server.crt'
    $key = Join-Path $CertsDir 'server.key'
    if ((Test-Path $crt) -and (Test-Path $key)) {
        Write-Info "Certificate already exists"
    } else {
        $ossl = Find-OpenSSL
        if ($ossl) {
            # openssl writes progress to stderr; under 'Stop' PS 5.1 would treat that as fatal
            $ErrorActionPreference = 'Continue'
            & $ossl req -x509 -newkey rsa:2048 -keyout $key -out $crt -days 3650 -nodes -subj "/CN=tak-video-restreamer" 2>$null
            $ErrorActionPreference = 'Stop'
        } elseif (Test-Path $VenvPython) {
            Write-Info "No OpenSSL - generating the cert with Python 'cryptography' instead"
            & $VenvPython -m pip install -q cryptography --disable-pip-version-check
            $pyCode = @'
import sys, datetime
from cryptography import x509
from cryptography.x509.oid import NameOID
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
k = rsa.generate_private_key(public_exponent=65537, key_size=2048)
n = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "tak-video-restreamer")])
now = datetime.datetime.now(datetime.timezone.utc)
c = (x509.CertificateBuilder().subject_name(n).issuer_name(n).public_key(k.public_key())
     .serial_number(x509.random_serial_number()).not_valid_before(now)
     .not_valid_after(now + datetime.timedelta(days=3650)).sign(k, hashes.SHA256()))
open(sys.argv[1], "wb").write(c.public_bytes(serialization.Encoding.PEM))
open(sys.argv[2], "wb").write(k.private_bytes(serialization.Encoding.PEM,
     serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()))
'@
            $pyFile = Join-Path $env:TEMP 'tak_gen_cert.py'
            Set-Content -Path $pyFile -Value $pyCode -Encoding ASCII
            & $VenvPython $pyFile $crt $key
            Remove-Item $pyFile -Force
        }
        if ((Test-Path $crt) -and (Test-Path $key)) { Write-Ok "Self-signed cert written to $CertsDir" }
        else { Write-Warn2 "Could not create a TLS certificate - RTSPS (port 8555) will be disabled at startup. Install OpenSSL and re-run setup to enable it." }
    }

    # --- 7. Multicast streams in mediaMTX.yml --------------------------------
    Write-Step 7 "Multicast ingest paths (mediaMTX.yml)"
    $cfg = Get-Content $ConfigSrc -Raw
    $pattern = '(?ms)^([ \t]*)# BEGIN MULTICAST PATHS\r?\n.*?^[ \t]*# END MULTICAST PATHS'
    if ($MulticastStreams) {
        if ($cfg -notmatch $pattern) { throw "Could not find the '# BEGIN/END MULTICAST PATHS' markers in mediaMTX.yml." }
        $lines = @('  # BEGIN MULTICAST PATHS')
        # "powershell -File" (and setup.bat) passes a,b as one string - split it ourselves
        $entries = $MulticastStreams | ForEach-Object { $_ -split ',' } | Where-Object { $_.Trim() }
        foreach ($s in $entries) {
            if ($s -notmatch '^\s*(?<name>[A-Za-z0-9_.\-]+)\s*=\s*(?<grp>\d{1,3}(\.\d{1,3}){3}):(?<port>\d{1,5})(@(?<nic>.+?))?\s*$') {
                throw "Bad -MulticastStreams entry '$s'. Use name=group:port or name=group:port@InterfaceName"
            }
            $first = [int]($Matches.grp.Split('.')[0])
            if ($first -lt 224 -or $first -gt 239) { throw "'$($Matches.grp)' is not a multicast address (must be 224.0.0.0 - 239.255.255.255)." }
            $src = "udp+mpegts://$($Matches.grp):$($Matches.port)"
            if ($Matches.nic) { $src += "?interface=$([uri]::EscapeDataString($Matches.nic.Trim()))" }
            $lines += "  $($Matches.name):"
            $lines += "    source: $src"
            Write-Info "$($Matches.name)  <-  $src"
        }
        $lines += '  # END MULTICAST PATHS'
        $cfg = [regex]::Replace($cfg, $pattern, ($lines -join "`n"))
        [IO.File]::WriteAllText($ConfigSrc, $cfg)   # UTF-8 without BOM
        Write-Ok "mediaMTX.yml updated"
    } else {
        $m = [regex]::Match($cfg, $pattern)
        $entries = ([regex]::Matches($m.Value, 'source:\s*(\S+)') | ForEach-Object { $_.Groups[1].Value })
        if ($entries) { Write-Ok "Current multicast sources: $($entries -join ', ')" }
        else { Write-Info "No multicast paths configured." }
        Write-Info "To change them: .\setup.ps1 -MulticastStreams `"name=239.x.x.x:port`""
    }

    # --- 8. Firewall (optional) ----------------------------------------------
    if ($AddFirewallRules) {
        Write-Step 8 "Windows Firewall rules"
        if (-not (Test-Admin)) {
            Write-Warn2 "-AddFirewallRules needs an Administrator PowerShell. Skipped."
        } else {
            $rules = @(
                @{ Name = 'TAK Video Restreamer - MediaMTX'; Program = $MediamtxExe },
                @{ Name = 'TAK Video Restreamer - Web UI';   Program = (Join-Path $VenvDir 'Scripts\python.exe') }
            )
            foreach ($r in $rules) {
                Get-NetFirewallRule -DisplayName $r.Name -ErrorAction SilentlyContinue | Remove-NetFirewallRule
                New-NetFirewallRule -DisplayName $r.Name -Direction Inbound -Action Allow `
                    -Program $r.Program -Profile Private, Domain | Out-Null
                Write-Ok "$($r.Name) (Private/Domain networks)"
            }
        }
    }

    # --- 9. Self-test MediaMTX config ----------------------------------------
    if (-not $SkipSelfTest) {
        Write-Step 9 "Self-test: start MediaMTX with the project config"
        $busy = Get-NetTCPConnection -LocalPort 8889 -State Listen -ErrorAction SilentlyContinue
        if ($busy) {
            Write-Warn2 "Port 8889 is already in use (is the restreamer already running?). Self-test skipped."
        } else {
            $testCfg = Join-Path $MediamtxDir 'mediamtx.selftest.yml'
            [IO.File]::WriteAllText($testCfg, (Get-LocalConfigText))
            $out = Join-Path $env:TEMP 'tak_mtx_selftest.out'
            $err = Join-Path $env:TEMP 'tak_mtx_selftest.err'
            $p = Start-Process -FilePath $MediamtxExe -ArgumentList "`"$testCfg`"" -WorkingDirectory $MediamtxDir `
                    -PassThru -WindowStyle Hidden -RedirectStandardOutput $out -RedirectStandardError $err
            $ok = $false
            for ($i = 0; $i -lt 10 -and -not $p.HasExited; $i++) {
                Start-Sleep -Milliseconds 500
                try { Invoke-RestMethod 'http://127.0.0.1:8889/v3/paths/list' -TimeoutSec 2 | Out-Null; $ok = $true; break } catch {}
            }
            if (-not $p.HasExited) { $p.Kill(); $p.WaitForExit(5000) | Out-Null }
            $log = (Get-Content $out, $err -ErrorAction SilentlyContinue) -join "`n"
            Remove-Item $testCfg, $out, $err -Force -ErrorAction SilentlyContinue
            if ($ok) {
                Write-Ok "MediaMTX started and the API answered"
                ($log -split "`n") | Where-Object { $_ -match 'MPEG-TS source|RTSP\]|ERR' } | ForEach-Object { Write-Info $_ }
            } else {
                Write-Host $log
                throw "MediaMTX failed the self-test - see its log above."
            }
        }
    }

    # --- Done ----------------------------------------------------------------
    Write-Host ""
    Write-Host "==============================================================" -ForegroundColor Green
    Write-Host " Setup complete." -ForegroundColor Green
    Write-Host "  Start the app:   double-click start.bat   (or .\run-local.ps1)"
    Write-Host "  Web UI:          https://localhost:3000    (admin / changeme)"
    Write-Host "  Multicast feeds: rtsp://<this-PC>:8554/<path name>"
    Write-Host "==============================================================" -ForegroundColor Green
    if ($script:Warnings.Count) {
        Write-Host ""
        Write-Host "Warnings:" -ForegroundColor Yellow
        $script:Warnings | ForEach-Object { Write-Host "  - $_" -ForegroundColor Yellow }
    }
    $exitCode = 0
} catch {
    Write-Host ""
    Write-Host "SETUP FAILED: $($_.Exception.Message)" -ForegroundColor Red
    Write-Host "Full log: $LogFile" -ForegroundColor Red
    $exitCode = 1
} finally {
    try { Stop-Transcript | Out-Null } catch {}
}
exit $exitCode
