param([Parameter(Mandatory=$true)][string]$Python,
      [Parameter(Mandatory=$true)][string]$Ledger,
      [Parameter(Mandatory=$true)][string]$DataRoot)
$ErrorActionPreference='Stop'
$taskName='MoneyFlow-DOT-Projection-Research'
if (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue) {
    throw 'Research projection task already exists; inspect before replacement.'
}
$scriptPath=Join-Path $PSScriptRoot 'research_loop_v1.py'
if (!(Test-Path -LiteralPath $Python) -or !(Test-Path -LiteralPath $Ledger)) { throw 'Missing interpreter or ledger.' }
$arguments='-B "'+$scriptPath+'" --ledger "'+$Ledger+'" --root "'+$DataRoot+'"'
$action=New-ScheduledTaskAction -Execute $Python -Argument $arguments
$trigger=New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
$settings=New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 3)
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Description 'Local DOT research projection only; no cloud or AI calls' | Out-Null
