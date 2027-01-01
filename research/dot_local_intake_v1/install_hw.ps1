param(
    [Parameter(Mandatory=$true)][string]$Repo,
    [Parameter(Mandatory=$true)][string]$Head
)
$ErrorActionPreference = 'Stop'
$taskName = 'DOT-HW-Intake-v1'
$root = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'DotIntakeHW'
if (Test-Path -LiteralPath $root) { throw 'Installation directory already exists; inspect it first.' }
if (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue) { throw 'Task already exists.' }
if ($Head -notmatch '^[0-9a-f]{40}$') { throw 'Full commit SHA required.' }
$Repo = (Resolve-Path -LiteralPath $Repo).Path
$python = (Get-Command python -ErrorAction Stop).Source
$python = (& $python -B -c 'import sys; print(sys.executable)').Trim()
$pythonw = Join-Path (Split-Path $python) 'pythonw.exe'
if (!(Test-Path -LiteralPath $pythonw)) { throw 'pythonw unavailable.' }
$codex = (Get-Command codex -ErrorAction Stop).Source
if (!(Test-Path -LiteralPath $codex)) { throw 'Codex executable unavailable.' }
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User
$acl = New-Object Security.AccessControl.DirectorySecurity
$acl.SetAccessRuleProtection($true, $false)
$inherit = [Security.AccessControl.InheritanceFlags]'ContainerInherit,ObjectInherit'
foreach ($principal in @($sid.Value, 'S-1-5-18', 'S-1-5-32-544')) {
    $s = New-Object Security.Principal.SecurityIdentifier($principal)
    $rule = New-Object Security.AccessControl.FileSystemAccessRule($s, 'FullControl', $inherit, 'None', 'Allow')
    $acl.AddAccessRule($rule)
}
[void][IO.Directory]::CreateDirectory($root, $acl)
$script = Join-Path $root 'intake.py'
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'intake.py') -Destination $script
& $python -B $script --state $root --repo $Repo --head $Head --codex $codex --init
if ($LASTEXITCODE -ne 0) { throw 'Initialization failed; task not registered.' }
$argsLine = '-B "' + $script + '" --state "' + $root + '" --repo "' + $Repo +
    '" --head ' + $Head + ' --codex "' + $codex + '"'
$action = New-ScheduledTaskAction -Execute $pythonw -Argument $argsLine -WorkingDirectory $root
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1)
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 5)
$principal = New-ScheduledTaskPrincipal -UserId $sid.Value -LogonType Interactive -RunLevel Limited
[void](Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal)
'INSTALL_REGISTERED'
