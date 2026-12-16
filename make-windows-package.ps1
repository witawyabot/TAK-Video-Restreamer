<#
  Builds "TAK Video Restreamer.zip" on the Desktop: a clean copy for another Windows PC.
  Leaves out everything that belongs to this PC: password, upstream and CoT settings,
  certificates, recordings, logs, the feed list and finished Raspberry Pi images.

  Usage:   powershell -ExecutionPolicy Bypass -File make-windows-package.ps1 [-Out <file.zip>]
#>
param([string]$Out = (Join-Path ([Environment]::GetFolderPath('Desktop')) 'TAK Video Restreamer.zip'))
$ErrorActionPreference = 'Stop'
$prog  = $PSScriptRoot
$top   = Split-Path -Parent $prog
$name  = 'TAK Video Restreamer'
$stage = Join-Path ([IO.Path]::GetTempPath()) ('takwin-' + [guid]::NewGuid().ToString('N').Substring(0, 8))
$root  = Join-Path $stage $name
if (Test-Path $Out) { throw "$Out already exists. Move or delete it first." }
try {
    New-Item -ItemType Directory -Force $root | Out-Null
    Copy-Item (Join-Path $top 'Start TAK Video Restreamer.bat'), (Join-Path $top 'Stop TAK Video Restreamer.bat') $root
    Copy-Item (Join-Path $top 'Manuals') $root -Recurse
    & robocopy.exe $prog (Join-Path $root 'Program') /E /NFL /NDL /NJH /NJS /NP `
        /XD (Join-Path $prog 'data') (Join-Path $prog 'pi-image-output') '__pycache__' `
        /XF '*.pyc' '*.log' '.env' 'auto.crt' 'auto.key' 'mediaMTX.yml.orig' (Join-Path $prog 'mediamtx-local\mediamtx.yml') (Join-Path $prog 'venv_media\pyvenv.cfg') | Out-Null
    if ($LASTEXITCODE -ge 8) { throw "Copying failed ($LASTEXITCODE)" }
    $global:LASTEXITCODE = 0

    # This PC's feeds use its own network adapters: start with an empty feed list
    $cfg = Join-Path $root 'Program\mediaMTX.yml'
    $t = [IO.File]::ReadAllText($cfg)
    $t = [regex]::Replace($t, '(?s)(# BEGIN MULTICAST PATHS\r?\n).*?[ \t]*# END MULTICAST PATHS', '$1  # END MULTICAST PATHS')
    [IO.File]::WriteAllText($cfg, $t, (New-Object System.Text.UTF8Encoding($false)))

    Write-Host 'Compressing (about a minute)...'
    & "$env:SystemRoot\System32\tar.exe" -C $stage -a -cf $Out $name
    if ($LASTEXITCODE -ne 0) { throw "Compressing failed ($LASTEXITCODE)" }
    Write-Host "Created $Out ($([math]::Round((Get-Item $Out).Length / 1MB)) MB)"
}
finally {
    if (Test-Path $stage) { Remove-Item $stage -Recurse -Force }
}