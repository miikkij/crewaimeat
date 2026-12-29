# What the uninstaller cannot do by itself (hooks.nsh runs this file, never on an update):
#
#   -Step stop     end the app's own programs, so that no file of theirs is in use
#   -Step remove   delete the app's data from this computer: only when the person ticked the box
#
# THE FOLDERS ARE NAMED HERE AND NOWHERE ELSE: <Local>\aimeat-agency\runtime (the person's agents, keys, log
# and settings, and the app's Python) and <Local>\aimeat-agency\engine (newer versions of the connection
# program). <Local> is the person's own LOCALAPPDATA, given by the uninstaller. An empty, short or relative one
# is refused, and so is a folder that is a link to somewhere else. A link INSIDE the folders is removed as a
# link and what it points to is left alone: that is how `rmdir /s` works, and tests/test_agency_uninstall.py
# holds it to that. Python and uv's own store are shared with other programs and stay.
#
# `remove` writes one line for each AIMEAT this computer was connected to: the page where the person removes
# the computer, which is what ends its keys there. Exit code: 0 done, 2 something could not be deleted, 3 refused.
#
# Windows PowerShell 5.1 runs this, so: ASCII only, and nothing newer than 5.1 knows.
param(
    [Parameter(Mandatory)][ValidateSet('stop', 'remove')][string]$Step,
    [string]$Local = '',
    [string]$Install = ''
)
$ErrorActionPreference = 'Stop'

function Get-Whole([string]$Path) {
    # The path in its plain form, or nothing when it is not a folder below a drive's root.
    if ($Path -notmatch '^[A-Za-z]:[\\/]+[^\\/]') { return $null }
    return [IO.Path]::GetFullPath($Path).TrimEnd('\')
}

function Test-Link([string]$Path) {
    return [bool]([IO.File]::GetAttributes($Path) -band [IO.FileAttributes]::ReparsePoint)
}

$localDir = Get-Whole $Local
if (-not $localDir -or $localDir.Length -lt 4 -or -not (Test-Path -LiteralPath $localDir -PathType Container)) {
    [Console]::Error.WriteLine('refused: no local application data folder')
    exit 3
}
$app = $localDir + '\aimeat-agency'
$data = @("$app\runtime", "$app\engine")

function Stop-Own {
    $under = @($data | ForEach-Object { "$_\" })
    $files = @()
    $installDir = Get-Whole $Install
    if ($installDir) {
        # The program's own files, not the whole folder: a person may have installed beside other programs.
        $under += "$installDir\resources\"
        $files = @("$installDir\aimeat-agency.exe", "$installDir\uv.exe")
    }
    # What the app's programs start and wait for. A browser the app opened is a child of the app as well, and
    # it is the person's: it is not in this list.
    $helpers = @('python.exe', 'pythonw.exe', 'node.exe', 'uv.exe', 'cmd.exe', 'ffmpeg.exe')
    $all = @(Get-CimInstance Win32_Process)
    $own = @{}
    foreach ($p in $all) {
        $exe = "$($p.ExecutablePath)"
        $line = "$($p.CommandLine)".TrimStart('"')
        if ($p.ProcessId -eq $PID) { continue }
        $hit = $files | Where-Object { $exe -eq $_ }
        if (-not $hit) {
            $hit = $under | Where-Object {
                $exe.StartsWith($_, [StringComparison]::OrdinalIgnoreCase) -or $line.StartsWith($_, [StringComparison]::OrdinalIgnoreCase)
            }
        }
        if ($hit) { $own[[int]$p.ProcessId] = $p }
    }
    do {
        $more = @($all | Where-Object {
                $parent = $own[[int]$_.ParentProcessId]
                $parent -and -not $own.ContainsKey([int]$_.ProcessId) -and $_.ProcessId -ne $PID -and
                $helpers -contains $_.Name -and $_.CreationDate -ge $parent.CreationDate
            })
        foreach ($p in $more) { $own[[int]$p.ProcessId] = $p }
    } while ($more.Count)
    foreach ($id in $own.Keys) { Stop-Process -Id $id -Force -ErrorAction SilentlyContinue }
    if ($own.Count) { Wait-Process -Id @($own.Keys) -Timeout 15 -ErrorAction SilentlyContinue }
}

function Get-Pages {
    # Read before anything is deleted. Only a plain address gets out of here: the text goes to the screen and
    # to the browser.
    $file = "$app\runtime\crewaimeat\.agency2\instances.json"
    if (-not (Test-Path -LiteralPath $file -PathType Leaf)) { return }
    try { $rows = Get-Content -LiteralPath $file -Raw -Encoding UTF8 | ConvertFrom-Json } catch { return }
    foreach ($row in $rows) {
        if ($row.computer -and "$($row.url)" -match '^https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?$') {
            "$($row.url)/v1/home?agents=1&view=computers"
        }
    }
}

function Remove-Whole([string]$Folder) {
    if (-not (Test-Path -LiteralPath $Folder)) { return $true }
    if (Test-Link $Folder) { return $false }
    # The connector's files lie deeper than 260 characters, hence \\?\. The path goes through the environment
    # and `!..!`, so that no character in a person's folder name means anything to cmd.
    $env:AIMEAT_REMOVE = "\\?\$Folder"
    for ($try = 0; $try -lt 5; $try++) {
        & "$env:SystemRoot\System32\cmd.exe" /d /v:on /c 'rmdir /s /q "!AIMEAT_REMOVE!" >nul 2>nul' | Out-Null
        if (-not (Test-Path -LiteralPath $Folder)) { return $true }
        Start-Sleep -Milliseconds 800
    }
    return $false
}

if ($Step -eq 'stop') {
    Stop-Own
    exit 0
}

if (-not (Test-Path -LiteralPath $app)) { exit 0 }
if (Test-Link $app) {
    [Console]::Error.WriteLine('refused: the folder is a link to another place')
    exit 3
}
$pages = @(Get-Pages | Select-Object -Unique -First 3)
Stop-Own
$left = @($data | Where-Object { -not (Remove-Whole $_) })
$pages
if ($left.Count) { exit 2 }
exit 0
