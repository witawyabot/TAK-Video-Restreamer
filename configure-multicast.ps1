<#
.SYNOPSIS
    Interactive multicast setup, run by start.bat before the app starts.

.DESCRIPTION
    Shows the multicast feeds currently in mediaMTX.yml. Press C within the
    countdown to change them:
      1. pick the network interface to listen on (from the adapters that are up)
      2. enter one or more multicast addresses (group:port) and stream names
    The block between "# BEGIN MULTICAST PATHS" and "# END MULTICAST PATHS"
    in mediaMTX.yml is rewritten. Press Enter, or let the countdown run out,
    to keep the current settings.

.PARAMETER TimeoutSeconds
    How long to wait for a key before starting with the current settings (default 10).
#>
[CmdletBinding()]
param([int]$TimeoutSeconds = 10)

$ErrorActionPreference = 'Stop'
$Root       = Split-Path -Parent $MyInvocation.MyCommand.Path
$ConfigFile = Join-Path $Root 'mediaMTX.yml'
$Pattern    = '(?ms)^[ \t]*# BEGIN MULTICAST PATHS\r?\n.*?^[ \t]*# END MULTICAST PATHS'

# --- Read current feeds from mediaMTX.yml -----------------------------------
function Get-CurrentFeeds {
    $cfg = Get-Content $ConfigFile -Raw
    $m = [regex]::Match($cfg, $Pattern)
    if (-not $m.Success) { throw "Could not find the '# BEGIN/END MULTICAST PATHS' markers in $ConfigFile" }
    $feeds = @()
    $rx = '(?m)^[ \t]+(?<name>[A-Za-z0-9_.\-]+):\s*\r?\n[ \t]+source:\s*udp\+mpegts://(?<grp>[\d.]+):(?<port>\d+)(?<query>\?\S*)?'
    foreach ($f in [regex]::Matches($m.Value, $rx)) {
        $nic = ''
        if ($f.Groups['query'].Value -match '[?&]interface=([^&]+)') { $nic = [uri]::UnescapeDataString($Matches[1]) }
        $feeds += [pscustomobject]@{ Name = $f.Groups['name'].Value; Address = "$($f.Groups['grp'].Value):$($f.Groups['port'].Value)"; Interface = $nic }
    }
    return ,$feeds
}

function Show-Feeds($feeds) {
    if (-not $feeds.Count) { Write-Host "  (none - multicast ingest is off)" -ForegroundColor DarkGray; return }
    foreach ($f in $feeds) {
        $nic = if ($f.Interface) { $f.Interface } else { 'Windows default' }
        Write-Host ("  {0,-20} {1,-22} interface: {2}" -f $f.Name, $f.Address, $nic)
    }
}

# --- Write feeds back into mediaMTX.yml -------------------------------------
function Save-Feeds($feeds, [string]$nic) {
    $lines = @('  # BEGIN MULTICAST PATHS')
    foreach ($f in $feeds) {
        $src = "udp+mpegts://$($f.Address)"
        if ($nic) { $src += "?interface=$([uri]::EscapeDataString($nic))" }
        $lines += "  $($f.Name):"
        $lines += "    source: $src"
    }
    $lines += '  # END MULTICAST PATHS'
    $cfg = Get-Content $ConfigFile -Raw
    $cfg = [regex]::Replace($cfg, $Pattern, ($lines -join "`n"))
    [IO.File]::WriteAllText($ConfigFile, $cfg, (New-Object System.Text.UTF8Encoding $false))
}

function Test-MulticastAddress([string]$s) {
    if ($s -notmatch '^\s*(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3}):(\d{1,5})\s*$') { return 'Use the form group:port, e.g. 239.1.1.1:5000' }
    $o = 1..4 | ForEach-Object { [int]$Matches[$_] }
    if ($o | Where-Object { $_ -gt 255 }) { return 'Each part of the IP must be 0-255.' }
    if ($o[0] -lt 224 -or $o[0] -gt 239) { return 'Not a multicast address - it must be between 224.0.0.0 and 239.255.255.255.' }
    $port = [int]$Matches[5]
    if ($port -lt 1 -or $port -gt 65535) { return 'Port must be 1-65535.' }
    $reserved = @(8554, 8555, 8000, 8001, 8002, 8003, 8004, 8005, 8006, 8007, 8888, 8889, 8890, 8892, 1935, 3000, 8087)
    if ($reserved -contains $port) { return "Port $port is already used by the restreamer - pick another." }
    return $null
}

function Read-WithDefault([string]$prompt, [string]$default) {
    $suffix = if ($default) { " [$default]" } else { '' }
    $v = Read-Host "$prompt$suffix"
    if ([string]::IsNullOrWhiteSpace($v)) { return $default }
    return $v.Trim()
}

# --- Wait for "C" (change) with a countdown ---------------------------------
function Wait-ForChange([int]$seconds) {
    if ([Console]::IsInputRedirected) {
        # No real keyboard (e.g. piped input) - fall back to a plain prompt
        $a = Read-Host "Type C to change multicast settings, or press Enter to keep them"
        return ($a -match '^\s*c')
    }
    while ([Console]::KeyAvailable) { [void][Console]::ReadKey($true) }   # flush stray keys
    for ($i = $seconds; $i -gt 0; $i--) {
        Write-Host -NoNewline ("`r  Press C to change, Enter to keep current settings ... {0,2}s " -f $i)
        $end = (Get-Date).AddSeconds(1)
        while ((Get-Date) -lt $end) {
            if ([Console]::KeyAvailable) {
                $k = [Console]::ReadKey($true)
                Write-Host ""
                return ($k.Key -eq 'C')
            }
            Start-Sleep -Milliseconds 50
        }
    }
    Write-Host ""
    return $false
}

# --- Main --------------------------------------------------------------------
Write-Host ""
Write-Host "=== Multicast settings ===" -ForegroundColor Cyan
$current = Get-CurrentFeeds
Write-Host "Current feeds in mediaMTX.yml:"
Show-Feeds $current
Write-Host ""

if (-not (Wait-ForChange $TimeoutSeconds)) {
    Write-Host "Keeping current multicast settings." -ForegroundColor Green
    exit 0
}

# 1. Network interface
$adapters = @(Get-NetAdapter -ErrorAction SilentlyContinue | Where-Object Status -eq 'Up' | Sort-Object Name)
Write-Host ""
Write-Host "Select the network interface to listen for multicast on:" -ForegroundColor Cyan
Write-Host "  [0] Windows default (let the OS choose)"
for ($i = 0; $i -lt $adapters.Count; $i++) {
    $a = $adapters[$i]
    $ip = (Get-NetIPAddress -InterfaceIndex $a.ifIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue | Select-Object -First 1).IPAddress
    if (-not $ip) { $ip = 'no IPv4' }
    Write-Host ("  [{0}] {1,-28} {2,-16} {3}" -f ($i + 1), $a.Name, $ip, $a.InterfaceDescription)
}
$currentNic = if ($current.Count) { $current[0].Interface } else { '' }
$defaultChoice = '0'
for ($i = 0; $i -lt $adapters.Count; $i++) { if ($adapters[$i].Name -eq $currentNic) { $defaultChoice = "$($i + 1)" } }
if (-not $currentNic -and $adapters.Count -eq 1) { $defaultChoice = '1' }
while ($true) {
    $c = Read-WithDefault "Interface number" $defaultChoice
    if ($c -match '^\d+$' -and [int]$c -ge 0 -and [int]$c -le $adapters.Count) { break }
    Write-Host "  Enter a number from 0 to $($adapters.Count)." -ForegroundColor Yellow
}
$nic = if ([int]$c -eq 0) { '' } else { $adapters[[int]$c - 1].Name }

# 2. Multicast feeds
Write-Host ""
Write-Host "Enter the multicast feed(s) to ingest." -ForegroundColor Cyan
Write-Host "Each feed becomes rtsp://<this-PC>:8554/<stream name>"
$feeds = @()
$n = 0
while ($true) {
    $n++
    $prev = if ($current.Count -ge $n) { $current[$n - 1] } else { $null }
    $defAddr = if ($prev) { $prev.Address } else { '' }
    while ($true) {
        $addr = Read-WithDefault "Feed $n multicast address (group:port)" $defAddr
        $err = if ($addr) { Test-MulticastAddress $addr } else { 'An address is required.' }
        if (-not $err -and ($feeds | Where-Object Address -eq $addr)) { $err = 'That address is already in the list.' }
        if (-not $err) { break }
        Write-Host "  $err" -ForegroundColor Yellow
    }
    $defName = if ($prev) { $prev.Name } else { "multicast-$n" }
    while ($true) {
        $name = Read-WithDefault "Feed $n stream name" $defName
        $err = $null
        if ($name -notmatch '^[A-Za-z0-9_.\-]+$') { $err = 'Use only letters, numbers, - _ and .' }
        elseif ($name -match '_hls$') { $err = "Names ending in _hls are reserved by the app." }
        elseif ($feeds | Where-Object Name -eq $name) { $err = 'That name is already used.' }
        if (-not $err) { break }
        Write-Host "  $err" -ForegroundColor Yellow
    }
    $feeds += [pscustomobject]@{ Name = $name; Address = $addr.Trim(); Interface = $nic }
    $more = Read-WithDefault "Add another feed? (y/N)" 'n'
    if ($more -notmatch '^\s*y') { break }
}

Save-Feeds $feeds $nic
Write-Host ""
Write-Host "Saved to mediaMTX.yml:" -ForegroundColor Green
Show-Feeds $feeds
exit 0
