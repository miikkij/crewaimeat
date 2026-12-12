# install-autostart.ps1 — start the fleet automatically at logon (Windows).
#
# After a reboot the OS must start ONE thing: scripts/start_fleet.ps1. It starts the serve daemon and
# its watchdog, the spawner and its watchdog, and the fleet host, so every approved agent comes back
# on its own. This registers a Scheduled Task that runs it, hidden, at logon.
#
# (Until 2026-12-12 this started crew-forge under scripts/watchdog.ps1, which launched one watchdog
# per crew. That per-process model is gone; re-run this script on a machine that still has the old
# task, and it replaces it.)
#
# Usage:   ./scripts/install-autostart.ps1
#          ./scripts/install-autostart.ps1 -TaskName crewaimeat-fleet
# Remove:  Unregister-ScheduledTask -TaskName crewaimeat-fleet -Confirm:$false

param(
    [string]$TaskName = "crewaimeat-fleet"
)

$root = (Resolve-Path "$PSScriptRoot\..").Path
$startFleet = Join-Path $root "scripts\start_fleet.ps1"

# The task of the old model, by its old default name: replaced, so a reboot does not start both.
if (Get-ScheduledTask -TaskName "crewaimeat-forge" -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName "crewaimeat-forge" -Confirm:$false
    Write-Host "Removed the old 'crewaimeat-forge' task (crew-forge under the per-crew watchdog)."
}

$action = New-ScheduledTaskAction `
    -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$startFleet`"" `
    -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -AtLogOn
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null

Write-Host "Registered scheduled task '$TaskName' to run scripts/start_fleet.ps1 at logon."
Write-Host "Remove with:  Unregister-ScheduledTask -TaskName $TaskName -Confirm:`$false"
