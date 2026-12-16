<#
  Builds tak-video-restreamer-linux.tar.gz: the files a Raspberry Pi (or any
  Debian-based Linux machine) needs to install TAK Video Restreamer.
  Leaves out the Windows-only parts (bundled Python, ffmpeg, MediaMTX, ...).

  Usage:   powershell -ExecutionPolicy Bypass -File make-pi-package.ps1
  Then copy the .tar.gz to the Pi and run there:
      tar xzf tak-video-restreamer-linux.tar.gz
      cd tak-video-restreamer
      sudo bash install.sh
#>
$ErrorActionPreference = 'Stop'
$src   = $PSScriptRoot
$name  = 'tak-video-restreamer'
$out   = Join-Path $src 'tak-video-restreamer-linux.tar.gz'
$stage = Join-Path ([IO.Path]::GetTempPath()) ("takpkg-" + [guid]::NewGuid().ToString('N'))
$root  = Join-Path $stage $name

$items = 'Dockerfile','docker','docker-compose.yml','.dockerignore','.env.example',
         'requirements.txt','main.py','vpn_agent.py','app','shared','utils','web','scripts',
         'mediaMTX.yml','install.sh','INSTALL-LINUX.md','LICENSE','NOTICE.md','licenses','README.md','DOCKER.md',
         'Dockerfile.standalone','docker-compose.standalone.yml','pi-image'

try {
    New-Item -ItemType Directory -Force $root | Out-Null
    foreach ($i in $items) {
        $p = Join-Path $src $i
        if (Test-Path $p) { Copy-Item $p -Destination $root -Recurse -Force }
    }
    Get-ChildItem $root -Recurse -Force -Directory -Filter '__pycache__' | Remove-Item -Recurse -Force
    Get-ChildItem $root -Recurse -Force -File -Include '*.pyc' | Remove-Item -Force

    # Linux line endings for scripts and config files
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    Get-ChildItem $root -Recurse -File -Include '*.sh','Dockerfile','*.yml','*.yaml','.env.example','.dockerignore','*.py','*.service','tak-restreamer' |
        ForEach-Object {
            $t = [IO.File]::ReadAllText($_.FullName)
            if ($t.Contains("`r")) { [IO.File]::WriteAllText($_.FullName, $t.Replace("`r`n", "`n"), $utf8) }
        }

    # Feeds are entered by the installer: ship the config with an empty feed list
    # (this PC's feeds use Windows adapter names that don't exist on the Pi)
    $cfg = Join-Path $root 'mediaMTX.yml'
    $t = [IO.File]::ReadAllText($cfg)
    $t = [regex]::Replace($t, '(?s)(# BEGIN MULTICAST PATHS\n).*?[ \t]*# END MULTICAST PATHS', '$1  # END MULTICAST PATHS')
    [IO.File]::WriteAllText($cfg, $t, $utf8)

    if (Test-Path $out) { Remove-Item $out -Force }
    & tar.exe -C $stage -czf $out $name
    if ($LASTEXITCODE -ne 0) { throw "tar failed ($LASTEXITCODE)" }
    $mb = [math]::Round((Get-Item $out).Length / 1MB, 1)
    Write-Host "Created $out ($mb MB)"
    Write-Host "Copy it to the Pi, e.g.:  scp `"$out`" pi@<pi-address>:~"
    Write-Host "Then on the Pi:  tar xzf tak-video-restreamer-linux.tar.gz && cd tak-video-restreamer && sudo bash install.sh"
}
finally {
    if (Test-Path $stage) { Remove-Item $stage -Recurse -Force }
}
