<#
  Builds a Raspberry Pi SD-card image on this Windows PC: Raspberry Pi OS Lite
  (64-bit) with Docker and TAK Video Restreamer already installed.
  Write the result to SD cards with Raspberry Pi Imager (Choose OS > Use custom).

  Needs Docker Desktop (only to run the Linux build tools - the Pi itself
  doesn't use it), internet access, and about 20 GB free disk space.

  Usage (right-click > Run with PowerShell, or):
      powershell -ExecutionPolicy Bypass -File build-pi-image.ps1
      powershell -ExecutionPolicy Bypass -File build-pi-image.ps1 -Hostname tak-pi
      powershell -ExecutionPolicy Bypass -File build-pi-image.ps1 -Base C:\Downloads\raspios-lite-arm64.img.xz

  -Hostname  default network name of the flashed Pis (Imager can still change it)
  -Base      a Raspberry Pi OS Lite 64-bit image you already downloaded (else the latest is downloaded)
  -Out       output folder (default: pi-image-output next to this script)
#>
param(
    [string]$Hostname = '',
    [string]$Base = '',
    [string]$Out = '',
    [switch]$NoPause
)
$ErrorActionPreference = 'Stop'
$src = $PSScriptRoot
if (-not $Out) { $Out = Join-Path $src 'pi-image-output' }
$started = Get-Date

function Step($t) { Write-Host ''; Write-Host "==> $t" -ForegroundColor Cyan }
function Fail($t) { Write-Host ''; Write-Host "Error: $t" -ForegroundColor Red; if (-not $NoPause -and $Host.Name -eq 'ConsoleHost') { Read-Host 'Press Enter to close' | Out-Null }; exit 1 }
function Docker-Ok { $ErrorActionPreference = 'Continue'; & docker info --format '{{.OSType}}' 2>$null | Out-String }

if ($Hostname -and $Hostname -notmatch '^[A-Za-z0-9-]{1,63}$') { Fail 'Hostname: use letters, numbers and - only.' }
if ($Base -and -not (Test-Path $Base)) { Fail "Base image not found: $Base" }

# --- 1. Docker Desktop ----------------------------------------------------------
Step '1/5  Checking Docker Desktop'
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    Fail 'Docker Desktop is not installed. Install it from docker.com, start it once, then run this again.'
}
$os = (Docker-Ok).Trim()
if (-not $os) {
    $exe = Join-Path $env:ProgramFiles 'Docker\Docker\Docker Desktop.exe'
    if (Test-Path $exe) {
        Write-Host 'Starting Docker Desktop (if it shows a window asking to accept its terms, accept them)...'
        Start-Process $exe
        for ($i = 0; $i -lt 60 -and -not $os; $i++) { Start-Sleep 5; $os = (Docker-Ok).Trim() }
    }
}
if (-not $os) { Fail 'Docker Desktop is not running. Open it, wait until it says "Engine running", then run this again.' }
if ($os -ne 'linux') { Fail 'Docker Desktop is set to Windows containers. Right-click its tray icon > "Switch to Linux containers", then run this again.' }
Write-Host 'Docker Desktop is running.'

$ErrorActionPreference = 'Continue'
$arch = (& docker run --rm --platform linux/arm64 debian:bookworm-slim uname -m 2>$null | Out-String).Trim()
$ErrorActionPreference = 'Stop'
if ($arch -ne 'aarch64') {
    Fail 'Docker Desktop cannot run 64-bit ARM programs here (needed to prepare the Pi image). Update Docker Desktop and try again.'
}
Write-Host 'ARM emulation works.'

$free = (Get-PSDrive ((Resolve-Path $src).Drive.Name)).Free / 1GB
if ($free -lt 20) { Fail ("Only {0:N0} GB free on this drive - about 20 GB is needed." -f $free) }

# --- 2. program files -----------------------------------------------------------
Step '2/5  Preparing the program files'
New-Item -ItemType Directory -Force $Out | Out-Null
& powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $src 'make-pi-package.ps1') | Out-Null
if ($LASTEXITCODE -ne 0) { Fail 'Could not make the program package (make-pi-package.ps1).' }
$pkg = Join-Path $src 'tak-video-restreamer-linux.tar.gz'
$stage = Join-Path $env:TEMP ('takpi-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory $stage | Out-Null
& tar.exe -xzf $pkg -C $stage
if ($LASTEXITCODE -ne 0) { Fail 'Could not unpack the program package.' }
$app = Join-Path $stage 'tak-video-restreamer'

try {
    # --- 3. the restreamer for 64-bit ARM --------------------------------------
    Step '3/5  Building the restreamer for the Pi (64-bit ARM) - 10 to 30 minutes the first time'
    & docker buildx build --platform linux/arm64 -t tak-video-restreamer:pi-build --load $app
    if ($LASTEXITCODE -ne 0) { Fail 'Building the restreamer failed - see the messages above.' }
    $imgTar = Join-Path $Out 'tak-video-restreamer-arm64.tar'
    & docker save -o $imgTar tak-video-restreamer:pi-build
    if ($LASTEXITCODE -ne 0) { Fail 'Saving the restreamer image failed.' }

    # --- 4. the Linux build tools ---------------------------------------------
    Step '4/5  Preparing the image tools'
    & docker build -q -t tak-pi-image-builder -f (Join-Path $app 'pi-image\builder.Dockerfile') (Join-Path $app 'pi-image') | Out-Null
    if ($LASTEXITCODE -ne 0) { Fail 'Could not prepare the image tools.' }

    # --- 5. assemble the SD-card image ----------------------------------------
    # Files go in and out with "docker cp": writing the big image straight into a
    # Windows folder from the container can leave a damaged file.
    Step '5/5  Assembling the SD-card image (downloads Raspberry Pi OS, installs Docker into it) - 20 to 40 minutes'
    $ctr = 'tak-pi-image-build'
    $ErrorActionPreference = 'Continue'; & docker rm -f $ctr 2>$null | Out-Null; $ErrorActionPreference = 'Stop'
    $runArgs = @('/pkg/pi-image/build-pi-image.sh', '--out', '/var/tmp/out',
                 '--docker-image', '/tak-video-restreamer-arm64.tar')
    if ($Hostname) { $runArgs += @('--hostname', $Hostname) }
    if ($Base) { $runArgs += @('--base', ('/' + (Split-Path $Base -Leaf))) }
    & docker create --name $ctr --privileged -v /dev:/dev tak-pi-image-builder bash @runArgs | Out-Null
    if ($LASTEXITCODE -ne 0) { Fail 'Could not create the build container.' }
    try {
        & docker cp $app "${ctr}:/pkg"
        & docker cp $imgTar "${ctr}:/"
        if ($Base) { & docker cp (Resolve-Path $Base).Path "${ctr}:/" }
        & docker start -a $ctr
        if ($LASTEXITCODE -ne 0) { Fail 'Assembling the image failed - see the messages above.' }
        Write-Host 'Copying the image to this PC...'
        & docker cp "${ctr}:/var/tmp/out/." $Out
        if ($LASTEXITCODE -ne 0) { Fail 'Could not copy the finished image out of the build container.' }
    }
    finally {
        $ErrorActionPreference = 'Continue'; & docker rm -f $ctr 2>$null | Out-Null; $ErrorActionPreference = 'Stop'
    }
}
finally {
    Remove-Item $stage -Recurse -Force -ErrorAction SilentlyContinue
    Remove-Item (Join-Path $Out 'tak-video-restreamer-arm64.tar') -Force -ErrorAction SilentlyContinue
}

$img = Get-ChildItem $Out -Filter 'tak-restreamer-pi-*.img.xz' | Sort-Object LastWriteTime | Select-Object -Last 1
if (-not $img) { Fail 'The image file was not created.' }
$infoFile = "$($img.FullName).info"
if (-not (Test-Path $infoFile)) { Fail "Missing $infoFile" }
$info = @{}
foreach ($line in Get-Content $infoFile) { $k, $v = $line -split '=', 2; if ($k) { $info[$k] = $v } }

# the copy on this PC must be exactly what was built and checked
Write-Host 'Checking the image file...'
$have = (Get-FileHash $img.FullName -Algorithm SHA256).Hash.ToLower()
if ($have -ne $info['image_download_sha256'] -or $img.Length -ne [int64]$info['image_download_size']) {
    Fail 'The image file on this PC does not match the one that was built (damaged while copying). Run this again.'
}
Write-Host 'Image file OK.'

# Raspberry Pi Imager manifest: lists this image as a proper OS, which turns on
# Imager's OS customisation (user, password, host name, Wi-Fi, SSH). Imager does
# not offer customisation for images picked with "Use custom".
$manifest = [ordered]@{
    imager = [ordered]@{
        devices = @(
            [ordered]@{ name = 'Raspberry Pi 5'; tags = @('pi5-64bit'); default = $true
                        icon = 'https://downloads.raspberrypi.com/imager/icons/RPi_5.png'
                        description = 'Raspberry Pi 5, 500 / 500+ and Compute Module 5'; matching_type = 'exclusive' },
            [ordered]@{ name = 'Raspberry Pi 4'; tags = @('pi4-64bit'); default = $false
                        icon = 'https://downloads.raspberrypi.com/imager/icons/RPi_4.png'
                        description = 'Raspberry Pi 4 Model B, 400 and Compute Module 4'; matching_type = 'inclusive' },
            [ordered]@{ name = 'Raspberry Pi 3 / Zero 2 W'; tags = @('pi3-64bit'); default = $false
                        icon = 'https://downloads.raspberrypi.com/imager/icons/RPi_3.png'
                        description = 'Raspberry Pi 3 Model B / B+ and Zero 2 W (slow for video)'; matching_type = 'inclusive' }
        )
    }
    os_list = @(
        [ordered]@{
            name = 'TAK Video Restreamer (Raspberry Pi OS Lite 64-bit)'
            description = "TAK Video Restreamer with Docker, built $($info['release_date']) from $($info['base'])"
            icon = 'https://downloads.raspberrypi.com/raspios_armhf/Raspberry_Pi_OS_(32-bit).png'
            url = ([Uri]$img.FullName).AbsoluteUri
            extract_size = [int64]$info['extract_size']
            extract_sha256 = $info['extract_sha256']
            image_download_size = [int64]$info['image_download_size']
            image_download_sha256 = $info['image_download_sha256']
            release_date = $info['release_date']
            init_format = $info['init_format']
            devices = @('pi5-64bit', 'pi4-64bit', 'pi3-64bit')
        }
    )
}
$mf = Join-Path $Out ($img.Name -replace '\.img\.xz$', '.rpi-imager-manifest')
[IO.File]::WriteAllText($mf, ($manifest | ConvertTo-Json -Depth 6), (New-Object System.Text.UTF8Encoding($false)))
Remove-Item $infoFile -Force

$mins = [int]((Get-Date) - $started).TotalMinutes
Write-Host ''
Write-Host ("Done in {0} min: {1} ({2:N1} GB)" -f $mins, $img.FullName, ($img.Length / 1GB)) -ForegroundColor Green
Write-Host ("Imager manifest:  {0}" -f $mf) -ForegroundColor Green
Write-Host ''
Write-Host 'To make an SD card (Raspberry Pi Imager 2.0 or newer):'
Write-Host '  1. Open Raspberry Pi Imager > APP OPTIONS > Content Repository: EDIT > Use custom file,'
Write-Host '     pick the .rpi-imager-manifest file above, then APPLY & RESTART. (Once per new image.)'
Write-Host '  2. Choose your Pi model, then OS "TAK Video Restreamer", then the SD card.'
Write-Host '  3. Customisation: host name, user name + password, Wi-Fi (if used), time zone, SSH on.'
Write-Host '  4. Write the card, put it in the Pi and power on. After about 5 minutes open'
Write-Host '     https://<pi-address>:3000 and sign in with admin / changeme.'
Write-Host 'Keep the .img.xz in this folder - the manifest points to it. If you move it, run'
Write-Host 'this script again or edit the "url" line in the manifest.'
if (-not $NoPause -and $Host.Name -eq 'ConsoleHost') { Read-Host 'Press Enter to close' | Out-Null }
