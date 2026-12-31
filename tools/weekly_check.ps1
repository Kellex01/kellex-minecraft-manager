<# Run the weekly update check on this PC, or stop doing so.

     powershell -ExecutionPolicy Bypass -File tools\weekly_check.ps1 -ServerProfile "<profile folder>"
     powershell -ExecutionPolicy Bypass -File tools\weekly_check.ps1 -ServerProfile "<profile folder>" -ReportTo "<owner/repo>"
     powershell -ExecutionPolicy Bypass -File tools\weekly_check.ps1 -Undo

   Copies the check into Folder, so switching branches here cannot break it (rerun
   after changing it), and adds one scheduled task: Thursdays at 5 AM, or as soon as
   this PC is on, as this user, without a window. No administrator rights needed.

   ServerProfile is the main Java server. The servers beside it are checked too.
   It repairs what is broken with what passed on a copy; -ReportOnly stops that.
   -ReportTo also keeps the report in an issue there. Use a private repository of
   yours that has server-report.yml, and sign in first with gh auth login. #>
param([string]$ServerProfile, [string]$Folder = "$env:USERPROFILE\Documents\Kellex Weekly Check", [string]$ReportTo, [switch]$ReportOnly, [switch]$Undo)
$ErrorActionPreference = 'Stop'
$name = 'Kellex Weekly Check'
if ($Undo) { Unregister-ScheduledTask -TaskName $name -Confirm:$false; "Removed the task. $Folder is still there."; exit 0 }
if (-not (Test-Path "$ServerProfile\profile.json")) { throw 'Give -ServerProfile the folder holding profile.json.' }

$app = "$Folder\app"
New-Item -ItemType Directory -Force "$app\tools\rehearse" | Out-Null
Copy-Item "$PSScriptRoot\..\client_pack.py" $app -Force
Get-ChildItem "$PSScriptRoot\rehearse" -File | Copy-Item -Destination "$app\tools\rehearse" -Force
Push-Location "$app\tools\rehearse"
try { & npm.cmd ci --no-audit --no-fund; if ($LASTEXITCODE) { throw 'npm ci failed' } } finally { Pop-Location }

$pythonw = & python -c "import sys,os;print(os.path.join(sys.base_prefix,'pythonw.exe'))"
if (-not (Test-Path $pythonw)) { throw 'pythonw.exe not found next to Python.' }
$extra = "$env:USERPROFILE\Documents\Kellex Client Updates\extra-mods"
$act = New-ScheduledTaskAction -Execute $pythonw -WorkingDirectory "$app\tools\rehearse" -Argument (
    "weekly.py --profile `"$ServerProfile`" --folder `"$Folder`" --extra `"$extra`" --wait-hours 12" + $(if ($ReportTo) { " --post `"$ReportTo`"" } else { '' }) + $(if ($ReportOnly) { '' } else { ' --fix' }))
$set = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 14) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$who = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName $name -Action $act -Settings $set -Principal $who -Force `
    -Trigger (New-ScheduledTaskTrigger -Weekly -DaysOfWeek Thursday -At 5am) | Out-Null
"Installed. Next run: $((Get-ScheduledTaskInfo -TaskName $name).NextRunTime)"
