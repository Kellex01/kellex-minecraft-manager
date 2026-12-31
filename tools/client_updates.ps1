<# Serve client updates from this PC from now on, or stop doing so.

     powershell -ExecutionPolicy Bypass -File tools\client_updates.ps1            install
     powershell -ExecutionPolicy Bypass -File tools\client_updates.ps1 -Undo      remove
     powershell -ExecutionPolicy Bypass -File tools\client_updates.ps1 -Prepare   only put
         "TURN ON.bat" and "TURN OFF.bat" in Folder, to double-click later

   Publish first (client_pack.py --publish "<Folder>\site"). Install adds exactly:
     - a copy of pack_host.py in Folder, so switching branches here cannot break it
     - a firewall rule: TCP 8766 in, from this PC's own network only
     - a scheduled task that starts the host, without a window, when this user signs in
   Undo removes the rule and the task and stops the host. It leaves Folder alone.
   Asks for administrator approval; the host itself runs without it. #>
param([string]$Folder = "$env:USERPROFILE\Documents\Kellex Client Updates",
      [string]$User = "$env:USERDOMAIN\$env:USERNAME", [string]$Pythonw, [switch]$Undo, [switch]$Prepare)
$ErrorActionPreference = 'Stop'
$name = 'Kellex Client Updates'; $port = 8766
$Folder = [IO.Path]::GetFullPath($Folder).TrimEnd('\')
$log = Join-Path $Folder 'install.log'

$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) {
    if (-not $Undo) {
        if (-not (Test-Path "$Folder\site\pack.toml")) { throw "Nothing published in $Folder\site yet." }
        if (Test-Path "$PSScriptRoot\..\pack_host.py") {   # not when run from Folder itself
            Copy-Item "$PSScriptRoot\..\pack_host.py", $PSCommandPath $Folder -Force
            foreach ($b in @(@('ON', ''), @('OFF', ' -Undo'))) {
                "@echo off`r`npowershell -NoProfile -ExecutionPolicy Bypass -File `"%~dp0client_updates.ps1`" -Folder `"%~dp0.`"$($b[1])`r`npause" |
                    Set-Content "$Folder\TURN $($b[0]).bat" -Encoding ascii
            }
        }
        if ($Prepare) { exit 0 }
        # Found here, not after elevation, where PATH may be another user's.
        $Pythonw = & python -c "import sys,os;print(os.path.join(sys.base_prefix,'pythonw.exe'))"
        if (-not (Test-Path $Pythonw)) { throw "pythonw.exe not found next to Python." }
    }
    $a = "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" -Folder `"$Folder`" -User `"$User`""
    if ($Undo) { $a += ' -Undo' } else { $a += " -Pythonw `"$Pythonw`"" }
    'Windows will ask for permission. Choose Yes.'
    $p = Start-Process powershell -Verb RunAs -WindowStyle Hidden -ArgumentList $a -Wait -PassThru
    Get-Content $log -ErrorAction SilentlyContinue
    exit $p.ExitCode
}

try {
    $task = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
    if ($task) { Stop-ScheduledTask -TaskName $name; Unregister-ScheduledTask -TaskName $name -Confirm:$false }
    Get-NetFirewallRule -DisplayName $name -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    if ($Undo) { "$(Get-Date) removed the task and the firewall rule" | Set-Content $log; exit 0 }

    # The rule first: a program that listens with no rule makes Windows ask, and
    # answering that with Cancel leaves a block behind.
    New-NetFirewallRule -DisplayName $name -Direction Inbound -Action Allow -Protocol TCP `
        -LocalPort $port -RemoteAddress LocalSubnet -Profile Any -Program $Pythonw | Out-Null
    $act = New-ScheduledTaskAction -Execute $Pythonw -Argument "pack_host.py site --port $port" -WorkingDirectory $Folder
    # No time limit: the default stops a task after three days.
    $set = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
    $who = New-ScheduledTaskPrincipal -UserId $User -LogonType Interactive -RunLevel Limited
    Register-ScheduledTask -TaskName $name -Action $act -Settings $set -Principal $who `
        -Trigger (New-ScheduledTaskTrigger -AtLogOn -User $User) | Out-Null
    Start-ScheduledTask -TaskName $name
    "$(Get-Date) installed the task and the firewall rule for $User" | Set-Content $log
} catch { "$(Get-Date) FAILED: $_" | Set-Content $log; exit 1 }
