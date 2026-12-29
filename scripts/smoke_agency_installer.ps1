# Install the built NSIS bundle and exercise its packaged backend in an isolated home.
# Provisioning downloads Python/dependencies; the smoke itself calls only loopback HTTP.
# THE INSTALLED PROGRAM ITSELF RUNS FIRST (`aimeat-agency.exe --self-check`): it sets the app up as a person's
# first start does and starts the connection program with the paths the shell gives it. Until 2.2.1 this script
# set those paths, in a form the shell never sends, and 2.2.0 went out green unable to connect any computer.
param([Parameter(Mandatory)][string]$Installer)
$ErrorActionPreference = 'Stop'
$installerPath = (Resolve-Path -LiteralPath $Installer).Path
$smokeRoot = Join-Path ([IO.Path]::GetTempPath()) ("agency-smoke-" + [guid]::NewGuid().ToString('N'))
# Installed where a person's copy goes (%LOCALAPPDATA%\aimeat-agency), not under the deeper temp folder:
# the connector's paths are long, and an install folder 60 characters deeper than any real one failed a
# smoke for a file that installs fine for a person (2026-12-04).
$installRoot = Join-Path $env:LOCALAPPDATA ("aimeat-agency-smoke-" + [guid]::NewGuid().ToString('N').Substring(0, 8))
New-Item -ItemType Directory -Path $smokeRoot | Out-Null
$cockpit = $null
$savedEnv = @{}
foreach ($name in @('LOCALAPPDATA','AIMEAT_HOME','AIMEAT_AGENCY_DATA','AIMEAT_AGENCY_NODE_DIR','AIMEAT_AGENCY_CONNECTOR_DIR','AIMEAT_AGENCY_ENGINE_ROOT','AIMEAT_AGENCY_NO_BROWSER','AIMEAT_AGENCY_TOKEN','AIMEAT_AGENCY_PORT','OTEL_SDK_DISABLED','CREWAI_TELEMETRY_DISABLED')) {
    $savedEnv[$name] = [Environment]::GetEnvironmentVariable($name, 'Process')
}
try {
    $setup = Start-Process -FilePath $installerPath -ArgumentList @('/S', "/D=$installRoot") -WindowStyle Hidden -PassThru -Wait
    if ($setup.ExitCode -ne 0) { throw "Installer failed: $($setup.ExitCode)" }
    if (-not (Test-Path -LiteralPath (Join-Path $installRoot 'aimeat-agency.exe'))) { throw 'Installed shell missing' }
    # An older installer leaves a newer installation as it is (the owner's computer, 2026-12-23: a 2.2.0 file
    # went over 2.2.1 without a word). Windows is told a newer version is here, and the installer is run again.
    $uninstall = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\aimeat-agency'
    $builtAs = (Get-ItemProperty -LiteralPath $uninstall).DisplayVersion
    $installedAt = (Get-Item -LiteralPath (Join-Path $installRoot 'uninstall.exe')).LastWriteTimeUtc
    Set-ItemProperty -LiteralPath $uninstall -Name DisplayVersion -Value '99.0.0'
    $older = Start-Process -FilePath $installerPath -ArgumentList @('/S', "/D=$installRoot") -WindowStyle Hidden -PassThru -Wait
    $after = (Get-ItemProperty -LiteralPath $uninstall).DisplayVersion
    Set-ItemProperty -LiteralPath $uninstall -Name DisplayVersion -Value $builtAs
    if ($older.ExitCode -eq 0 -or $after -ne '99.0.0' -or (Get-Item -LiteralPath (Join-Path $installRoot 'uninstall.exe')).LastWriteTimeUtc -ne $installedAt) {
        throw "An older installer replaced a newer installation (exit $($older.ExitCode), version now $after)"
    }
    Write-Host "Older installer: refused over a newer version (exit $($older.ExitCode))"
    $runtime = @(Get-ChildItem -LiteralPath $installRoot -Directory -Recurse | Where-Object Name -eq 'runtime-src')
    $uv = @(Get-ChildItem -LiteralPath $installRoot -File -Recurse -Filter 'uv.exe')
    if ($runtime.Count -ne 1 -or $uv.Count -ne 1) { throw 'Expected one packaged runtime and one uv sidecar' }
    $runtimePath = $runtime[0].FullName
    foreach ($file in @('pyproject.toml','uv.lock','src/crewaimeat/aimeatagency/static/index.html')) {
        if (-not (Test-Path -LiteralPath (Join-Path $runtimePath $file))) { throw "Packaged resource missing: $file" }
    }
    # agency 2.0 ships its own engine: a portable Node and the AIMEAT connector, never the machine's.
    # [\\/] and not [\/]: in a .NET pattern [\/] is the forward slash alone, and an
    # installed path on Windows has backslashes, so that pattern found no connector (the second release
    # run of agency-v2.0.0, 2026-10-22).
    $nodeExe = @(Get-ChildItem -LiteralPath $installRoot -File -Recurse -Filter 'node.exe' | Where-Object { $_.Directory.Name -eq 'node' })
    $connectorJs = @(Get-ChildItem -LiteralPath $installRoot -File -Recurse -Filter 'aimeat.js' | Where-Object { $_.FullName -match 'connector[\\/]node_modules[\\/]aimeat[\\/]dist[\\/]bin' })
    if ($nodeExe.Count -ne 1 -or $connectorJs.Count -ne 1) { throw 'Expected one bundled node.exe and one bundled connector' }
    $connectorVersion = & $nodeExe[0].FullName $connectorJs[0].FullName --version
    if ($LASTEXITCODE -ne 0) { throw 'Bundled connector does not run on the bundled node' }
    Write-Host "Bundled engine: node $(& $nodeExe[0].FullName --version), $connectorVersion"
    $exe = Join-Path $installRoot 'aimeat-agency.exe'
    $env:LOCALAPPDATA = Join-Path $smokeRoot 'local'  # where the app puts its runtime: never a real person's
    New-Item -ItemType Directory -Path $env:LOCALAPPDATA | Out-Null
    $shell = Start-Process -FilePath $exe -ArgumentList '--self-check' -PassThru -RedirectStandardOutput (Join-Path $smokeRoot 'shell.log') -RedirectStandardError (Join-Path $smokeRoot 'shell.err.log')
    if (-not $shell.WaitForExit(900000)) { Stop-Process -Id $shell.Id -Force; throw 'The installed program did not finish its self-check in 15 minutes' }
    $runtimePath = Join-Path $env:LOCALAPPDATA 'aimeat-agency/runtime/crewaimeat'
    $checkFile = Join-Path $runtimePath '.agency2/self-check.json'
    if (-not (Test-Path -LiteralPath $checkFile)) { throw "The installed program left no self-check (exit $($shell.ExitCode))" }
    $check = Get-Content -Raw -LiteralPath $checkFile | ConvertFrom-Json
    if (-not $check.ok) { throw "The installed program cannot start its connection: $($check.error)" }
    if ($shell.ExitCode -ne 0) { throw "The self-check passed and the program left with $($shell.ExitCode)" }
    Write-Host "Installed program: connection started and answered in $($check.seconds) s"
    $listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
    $listener.Start()
    $port = $listener.LocalEndpoint.Port
    $listener.Stop()
    $env:AIMEAT_HOME = Join-Path $smokeRoot 'home'
    $env:AIMEAT_AGENCY_DATA = Join-Path $smokeRoot 'data'
    $env:AIMEAT_AGENCY_NODE_DIR = $nodeExe[0].Directory.FullName
    $env:AIMEAT_AGENCY_CONNECTOR_DIR = $connectorJs[0].Directory.Parent.Parent.Parent.Parent.FullName
    $env:AIMEAT_AGENCY_ENGINE_ROOT = Join-Path $smokeRoot 'engine'
    $env:AIMEAT_AGENCY_NO_BROWSER = '1'
    $env:AIMEAT_AGENCY_TOKEN = [guid]::NewGuid().ToString('N')
    $env:AIMEAT_AGENCY_PORT = "$port"
    $env:OTEL_SDK_DISABLED = 'true'
    $env:CREWAI_TELEMETRY_DISABLED = 'true'
    $python = Join-Path $runtimePath '.venv/Scripts/python.exe'
    $cockpit = Start-Process -FilePath $python -ArgumentList @('-m','crewaimeat.aimeatagency') -WorkingDirectory $runtimePath -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $smokeRoot 'cockpit.log') -RedirectStandardError (Join-Path $smokeRoot 'cockpit.err.log')
    $base = "http://127.0.0.1:$port"
    $ready = $false
    for ($attempt = 0; $attempt -lt 90; $attempt++) {
        if ($cockpit.HasExited) { throw 'Packaged cockpit exited before readiness' }
        try { $ready = (Invoke-RestMethod "$base/healthz" -TimeoutSec 2).ok } catch { $ready = $false }
        if ($ready) { break }
        Start-Sleep -Seconds 1
    }
    if (-not $ready) { throw 'Packaged cockpit did not become ready' }
    $denied = Invoke-WebRequest "$base/api/state" -SkipHttpErrorCheck
    if ($denied.StatusCode -ne 401) { throw 'Missing token was not rejected' }
    $headers = @{Authorization = "Bearer $env:AIMEAT_AGENCY_TOKEN"}
    $state = Invoke-RestMethod "$base/api/state" -Headers $headers
    if (-not ($state.engine.bundled -and $state.engine.ok)) { throw "Bundled engine not in use: $($state.engine | ConvertTo-Json -Compress)" }
    # The cockpit says the version the installer was built as: the release workflow holds the tag to tauri.conf.json.
    $expected = (Get-Content -Raw -LiteralPath (Join-Path $PSScriptRoot '../aimeat-agency/src-tauri/tauri.conf.json') | ConvertFrom-Json).version
    if ($state.version -ne $expected) { throw "Cockpit says version $($state.version), the installer was built as $expected" }
    # A new installation starts from the computer: nothing connected and no model until the person says so.
    if (@($state.instances).Count -ne 0 -or $null -ne $state.model.source) { throw "A new installation is not empty: $($state | ConvertTo-Json -Depth 6 -Compress)" }
    $health = Invoke-RestMethod "$base/api/health" -Headers $headers
    if (-not ($health.rows | Where-Object id -eq 'engine' | Where-Object level -eq 'ok')) { throw 'Health view does not report the bundled engine as ok' }
    $page = Invoke-WebRequest "$base/?boot=$env:AIMEAT_AGENCY_TOKEN"
    if ($page.Content -match '__AGENCY_TOKEN__') { throw 'Cockpit token injection failed' }
    Write-Host 'Installer smoke passed: the installed program starts its connection, bundle resources, bundled engine, provisioning, health, auth and HTML.'

    # THE UNINSTALLER, three times over. It works on the real %LOCALAPPDATA%\aimeat-agency and the real start-up
    # entry of whoever runs it, so only on a CI machine, and never where that folder is somebody's.
    $env:LOCALAPPDATA = $savedEnv['LOCALAPPDATA']
    $app = Join-Path $env:LOCALAPPDATA 'aimeat-agency'
    if ($env:GITHUB_ACTIONS -ne 'true' -or (Test-Path -LiteralPath $app)) {
        Write-Host 'Uninstaller: not tried here (only on a CI machine without the app)'
    } else {
        Stop-Process -Id $cockpit.Id -Force
        $outside = Join-Path $smokeRoot 'outside'
        New-Item -ItemType Directory -Force -Path "$app\runtime\crewaimeat\.agency2", "$app\engine", $outside | Out-Null
        Set-Content -LiteralPath "$outside\kept.txt" -Value 'kept'
        Set-Content -LiteralPath "$app\runtime\crewaimeat\.agency2\instances.json" -Value '[{"url":"https://aimeat.example","computer":{"name":"smoke"}}]'
        New-Item -ItemType Junction -Path "$app\runtime\link" -Target $outside | Out-Null
        $run = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
        if (-not (Test-Path -LiteralPath $run)) { New-Item -Path $run | Out-Null }
        Set-ItemProperty -LiteralPath $run -Name 'aimeat-agency' -Value "`"$exe`" --tray"
        $agent = Start-Process -FilePath $nodeExe[0].FullName -ArgumentList @('-e', '"setInterval(()=>{},1000)"') -WindowStyle Hidden -PassThru
        # A copy with `_?=` runs where it is, so that it can be waited for and used again.
        $remover = Join-Path $smokeRoot 'uninstall.exe'
        Copy-Item -LiteralPath (Join-Path $installRoot 'uninstall.exe') -Destination $remover
        $has = { [bool](Get-ItemProperty -LiteralPath $run).PSObject.Properties['aimeat-agency'] }
        Start-Process -FilePath $remover -ArgumentList @('/S', '/UPDATE', '/DELETEAPPDATA', "_?=$installRoot") -Wait
        if (-not (Test-Path -LiteralPath "$app\runtime\crewaimeat") -or -not (& $has)) { throw 'An update took the data or the start-up entry' }
        if (-not $agent.WaitForExit(5000)) { throw 'The uninstaller left a program of the app running' }
        Start-Process -FilePath $remover -ArgumentList @('/S', "_?=$installRoot") -Wait
        if (-not (Test-Path -LiteralPath "$app\runtime\crewaimeat")) { throw 'The uninstaller took the data without being told to' }
        if (& $has) { throw 'The uninstaller left the start-up entry' }
        Start-Process -FilePath $remover -ArgumentList @('/S', '/DELETEAPPDATA', "_?=$installRoot") -Wait
        if (Test-Path -LiteralPath $app) { throw "The uninstaller left data: $((Get-ChildItem -LiteralPath $app -Recurse -Force | Select-Object -First 5).FullName)" }
        if (-not (Test-Path -LiteralPath "$outside\kept.txt")) { throw 'The uninstaller followed a link out of the data folder' }
        Write-Host 'Uninstaller: an update keeps the data, the box deletes it, the start-up entry and the programs are gone.'
    }
} catch {
    foreach ($log in @('shell.log','shell.err.log','cockpit.log','cockpit.err.log')) {
        $logPath = Join-Path $smokeRoot $log
        if (Test-Path -LiteralPath $logPath) { Get-Content -LiteralPath $logPath -Tail 80 }
    }
    throw
} finally {
    if ($cockpit -and -not $cockpit.HasExited) { Stop-Process -Id $cockpit.Id -Force }
    foreach ($name in $savedEnv.Keys) { [Environment]::SetEnvironmentVariable($name, $savedEnv[$name], 'Process') }
    # Leave logs/artifacts in this unique temporary directory for a failed-run diagnosis.
    Write-Host "Smoke diagnostics: $smokeRoot"
}
