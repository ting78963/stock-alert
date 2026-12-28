param([Parameter(Mandatory=$true)][string]$Pythonw,
      [Parameter(Mandatory=$true)][string]$Root,
      [Parameter(Mandatory=$true)][string]$Profile,
      [Parameter(Mandatory=$true)][string]$Forward,
      [Parameter(Mandatory=$true)][string]$History,
      [Parameter(Mandatory=$true)][string]$Heartbeat)
$ErrorActionPreference='Stop'
$name='MoneyFlow-DOT-Projection-Research'
if (!(Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue)) { throw 'Existing research task missing' }
foreach ($p in @($Pythonw,$Root,$Profile,$Forward,$History,$Heartbeat)) {
    if (!(Test-Path -LiteralPath $p)) { throw 'Required local path missing' }
}
$script=Join-Path $PSScriptRoot 'surface_dashboard_sync_v1.py'
$argsLine='-B "'+$script+'" --root "'+$Root+'" --profile "'+$Profile+'" --forward "'+$Forward+
    '" --history "'+$History+'" --heartbeat "'+$Heartbeat+'" --authorize-cloud-write --watch'
$action=New-ScheduledTaskAction -Execute $Pythonw -Argument $argsLine
$settings=New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 5) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Set-ScheduledTask -TaskName $name -Action $action -Settings $settings | Out-Null
Start-ScheduledTask -TaskName $name
