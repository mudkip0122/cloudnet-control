param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('PC-01', 'PC-02', 'PC-03')]
    [string]$PcId,

    [switch]$RunAtLogon
)

$ErrorActionPreference = 'Stop'
$PcId = $PcId.ToUpperInvariant()
$launcherName = switch ($PcId) {
    'PC-01' { 'Start PC-01 Process Control.cmd' }
    'PC-02' { 'Start PC-02 Exam Control.cmd' }
    'PC-03' { 'Start PC-03 Process Control.cmd' }
}
$launcher = Join-Path $PSScriptRoot $launcherName

if ($RunAtLogon) {
    $pcIdPattern = '(?i)(?:^|\s)--pc-id(?:\s+|=)"?' + [regex]::Escape($PcId) + '(?:"|\s|$)'
    $runningAgent = Get-CimInstance Win32_Process -Filter "Name = 'python.exe' OR Name = 'pythonw.exe'" |
        Where-Object {
            $_.CommandLine -match '(?i)(?:^|\s)-m\s+agent\.main(?:\s|$)' -and
            $_.CommandLine -match $pcIdPattern
        } |
        Select-Object -First 1
    if ($runningAgent) {
        exit 0
    }

    & $launcher /background
    exit $LASTEXITCODE
}

if (-not (Test-Path -LiteralPath $launcher -PathType Leaf) -or
    -not (Test-Path -LiteralPath (Join-Path $PSScriptRoot '.venv\Scripts\python.exe') -PathType Leaf)) {
    throw "Missing the $PcId launcher or project Python environment."
}

$logonUser = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$taskName = "CloudNet Control $PcId Agent"
$actionArgs = '-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy RemoteSigned -File "' +
    $PSCommandPath + '" -PcId ' + $PcId + ' -RunAtLogon'
$action = New-ScheduledTaskAction -Execute (Join-Path $PSHOME 'powershell.exe') -Argument $actionArgs -WorkingDirectory $PSScriptRoot
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $logonUser
$principal = New-ScheduledTaskPrincipal -UserId $logonUser -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName $taskName -Description "Start the CloudNet Control $PcId Agent at Windows sign-in." `
    -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force |
    Select-Object TaskName, State
