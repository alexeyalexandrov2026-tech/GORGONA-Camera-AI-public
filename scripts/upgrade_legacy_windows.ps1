# SPDX-License-Identifier: AGPL-3.0-only
# Historical 1.0.5 cold upgrade only. Never pass a newer build to this script.
# Queue does NOT reboot or stop processes. Resume runs after the next Windows boot.
[CmdletBinding()]
param(
    [ValidateSet('Inspect', 'Queue', 'Resume', 'Cancel', 'Recover')][string]$Mode = 'Inspect',
    [string]$Installer,
    [switch]$ValidationMode,
    [switch]$Library
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
# Do not inherit incompatible PowerShell 7 modules from a parent application's
# PSModulePath when this helper is launched with Windows PowerShell 5.1.
Import-Module (Join-Path $PSHOME 'Modules\Microsoft.PowerShell.Utility\Microsoft.PowerShell.Utility.psd1') -Force
if ($PSVersionTable.PSVersion.Major -eq 5) {
    Import-Module (Join-Path $PSHOME 'Modules\CimCmdlets\CimCmdlets.psd1') -Force
    Import-Module (Join-Path $PSHOME 'Modules\ScheduledTasks\ScheduledTasks.psd1') -Force
}
$script:InstallRoot = Join-Path $env:LOCALAPPDATA 'Programs\GORGONA'
$script:StageRoot = Join-Path $env:LOCALAPPDATA 'GORGONA\LegacyUpgrade-1.0.5'
$script:ExpectedHash = 'F9C98FA2DE99FF980232C681ECC9417E2A49C424C53B47D58E873F757445AE33'
$script:RunOnceName = 'GORGONA-LegacyUpgrade-1.0.5'
$script:TaskName = 'GORGONA Camera Monitor'
$script:RunName = 'GorgonaOneCherubim'
$script:RunKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$script:OnceKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\RunOnce'
$script:Port = 8765
if ($ValidationMode) {
    $script:InstallRoot = Join-Path $env:LOCALAPPDATA 'Programs\GORGONA-Release-Validation'
    $script:StageRoot = Join-Path $env:LOCALAPPDATA 'GORGONA\LegacyUpgrade-Validation'
    $script:RunOnceName = 'GORGONA-LegacyUpgrade-Validation'
    $script:Port = 18868
    # Validation uses a separate installer AppId; never redirect the production installer.
    $script:ExpectedHash = ''
}

function Assert-PlainPath([string]$Path) {
    $itemPath = [IO.Path]::GetFullPath($Path)
    while ($itemPath) {
        if (Test-Path -LiteralPath $itemPath) {
            if ((Get-Item -LiteralPath $itemPath -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {
                throw 'Junction/symlink paths are not supported for this upgrade'
            }
        }
        $itemPath = Split-Path -Parent $itemPath
    }
}

function Get-BootId {
    (Get-CimInstance Win32_OperatingSystem).LastBootUpTime.ToUniversalTime().Ticks.ToString()
}

function Get-OwnedProcesses {
    @(Get-CimInstance Win32_Process | Where-Object {
        $_.ExecutablePath -and $_.ExecutablePath.StartsWith($script:InstallRoot + '\', [StringComparison]::OrdinalIgnoreCase)
    })
}

function Get-MonitorProcesses {
    $python = Join-Path $script:InstallRoot 'runtime\pythonw.exe'
    $runner = [regex]::Escape((Join-Path $script:InstallRoot 'scripts\run_service.py'))
    $command = '^\s*("[^"]+"|\S+)\s+("' + $runner + '"|' + $runner + ')(\s+--worker)?\s*$'
    @(Get-OwnedProcesses | Where-Object {
        $_.ExecutablePath -ieq $python -and $_.CommandLine -match $command
    })
}

function Get-UpgradeInstallers($State) {
    $logPath = [regex]::Escape((Join-Path $script:StageRoot 'setup.log'))
    @(Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object {
        $_.ExecutablePath -ieq $State.installer -or $_.CommandLine -match $logPath
    })
}

function Get-RegistryValue([string]$Key, [string]$Name) {
    if (Test-Path -LiteralPath $Key) { (Get-Item -LiteralPath $Key).GetValue($Name, $null) }
}

function Get-StartupSnapshot {
    $task = Get-ScheduledTask -TaskName $script:TaskName -TaskPath '\' -ErrorAction SilentlyContinue
    $taskOwned = $false
    $taskEnabled = $false
    if ($task) {
        $actions = @($task.Actions)
        $taskOwned = $actions.Count -eq 1 -and
            $actions[0].Execute.Trim('"') -ieq (Join-Path $script:InstallRoot 'runtime\pythonw.exe') -and
            $actions[0].Arguments.Trim('"') -ieq (Join-Path $script:InstallRoot 'scripts\run_service.py')
        if (-not $taskOwned -and -not $ValidationMode) { throw 'Autostart task belongs to another installation' }
        if ($taskOwned) { $taskEnabled = [bool]$task.Settings.Enabled }
    }
    $registry = Get-RegistryValue $script:RunKey $script:RunName
    $target = '"' + (Join-Path $script:InstallRoot 'runtime\pythonw.exe') + '" "' +
        (Join-Path $script:InstallRoot 'scripts\run_service.py') + '"'
    $registryOwned = $null -ne $registry -and $registry -ieq $target
    if ($null -ne $registry -and -not $registryOwned -and -not $ValidationMode) {
        throw 'Autostart registry value belongs to another installation'
    }
    $kind = if ($registryOwned) { (Get-Item -LiteralPath $script:RunKey).GetValueKind($script:RunName).ToString() } else { 'String' }
    [pscustomobject]@{ taskOwned = $taskOwned; taskEnabled = $taskEnabled;
        registryOwned = $registryOwned; registryTarget = $(if ($registryOwned) { $registry } else { '' }); registryKind = $kind }
}

function Get-OnceCommand {
    $shell = Join-Path $env:WINDIR 'System32\WindowsPowerShell\v1.0\powershell.exe'
    '"' + $shell + '" -NoProfile -WindowStyle Hidden -File "' +
        (Join-Path $script:StageRoot 'resume.ps1') + '" -Mode Resume' + $(if ($ValidationMode) { ' -ValidationMode' } else { '' })
}

function Assert-Installer([string]$Path, [string]$Hash) {
    # The read-only source may be a OneDrive cloud placeholder. Execution uses
    # a hash-verified copy in the separately checked, non-reparse staging root.
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { throw 'Installer not found' }
    if ($ValidationMode -and (Split-Path -Leaf $Path) -ne 'GORGONA-Lifecycle-Test-1.0.5.exe') {
        throw 'Validation must use its separate installer AppId'
    }
    if (-not $ValidationMode -and (Split-Path -Leaf $Path) -ne 'GORGONA-Setup-1.0.5.exe') {
        throw 'Unexpected production installer filename'
    }
    if ($Hash -notmatch '^[0-9A-Fa-f]{64}$' -or (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash -ine $Hash) {
        throw 'Installer SHA256 does not match the verified release'
    }
}

function Save-State($State) {
    $temp = Join-Path $script:StageRoot 'state.tmp'
    $target = Join-Path $script:StageRoot 'state.json'
    $State | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $temp -Encoding UTF8
    if (Test-Path -LiteralPath $target) {
        [IO.File]::Replace($temp, $target, (Join-Path $script:StageRoot 'state.previous.json'))
    }
    else { [IO.File]::Move($temp, $target) }
}

function Read-State {
    Assert-PlainPath $script:StageRoot
    $state = Get-Content -LiteralPath (Join-Path $script:StageRoot 'state.json') -Raw | ConvertFrom-Json
    if ($state.version -ne 1 -or $state.root -ine $script:InstallRoot -or
        $state.validation -ne [bool]$ValidationMode -or $state.bootId -notmatch '^\d+$' -or
        $state.installer -ine (Join-Path $script:StageRoot $(if ($ValidationMode) { 'GORGONA-Lifecycle-Test-1.0.5.exe' } else { 'GORGONA-Setup-1.0.5.exe' }))) {
        throw 'Invalid or foreign upgrade journal'
    }
    if (-not $ValidationMode -and $state.hash -ine $script:ExpectedHash) { throw 'Unexpected release hash in journal' }
    $expectedTarget = '"' + (Join-Path $script:InstallRoot 'runtime\pythonw.exe') + '" "' +
        (Join-Path $script:InstallRoot 'scripts\run_service.py') + '"'
    if ($state.startup.registryOwned -and $state.startup.registryTarget -ine $expectedTarget) {
        throw 'Foreign registry target in journal'
    }
    $state
}

function Restore-Startup($Snapshot) {
    if ($Snapshot.taskOwned) {
        $current = Get-StartupSnapshot
        if (-not $current.taskOwned) { throw 'Original autostart task has changed; refusing to overwrite it' }
        if ($Snapshot.taskEnabled) {
            Enable-ScheduledTask -TaskName $script:TaskName -TaskPath '\' | Out-Null
        } else {
            Disable-ScheduledTask -TaskName $script:TaskName -TaskPath '\' | Out-Null
        }
    }
    if ($Snapshot.registryOwned) {
        $currentValue = Get-RegistryValue $script:RunKey $script:RunName
        if ($null -ne $currentValue -and $currentValue -ine $Snapshot.registryTarget) { throw 'Refusing to overwrite changed registry autostart' }
        New-ItemProperty -LiteralPath $script:RunKey -Name $script:RunName -Value $Snapshot.registryTarget -PropertyType $Snapshot.registryKind -Force | Out-Null
    }
}

function Remove-OwnedRunOnce {
    $existing = Get-RegistryValue $script:OnceKey $script:RunOnceName
    if ($existing -eq (Get-OnceCommand)) {
        Remove-ItemProperty -LiteralPath $script:OnceKey -Name $script:RunOnceName
    } elseif ($null -ne $existing) { throw 'RunOnce entry changed; refusing to remove it' }
}

function Start-PreviousMonitor([bool]$WasRunning) {
    if ($WasRunning -and @(Get-MonitorProcesses).Count -eq 0) {
        $runner = Join-Path $script:InstallRoot 'scripts\run_service.py'
        Start-Process -FilePath (Join-Path $script:InstallRoot 'runtime\pythonw.exe') -ArgumentList ('"' + $runner + '"') -WorkingDirectory $script:InstallRoot -WindowStyle Hidden
    }
}

function Queue-Upgrade([string]$SourceInstaller) {
    Assert-PlainPath $script:StageRoot
    Assert-PlainPath $script:InstallRoot
    $hash = if ($ValidationMode) { (Get-FileHash -LiteralPath $SourceInstaller).Hash } else { $script:ExpectedHash }
    Assert-Installer $SourceInstaller $hash
    if (Test-Path -LiteralPath $script:StageRoot) { throw 'Upgrade staging already exists; inspect or cancel it first' }
    if ((Get-PSDrive -Name ([IO.Path]::GetPathRoot($script:StageRoot).TrimEnd('\').TrimEnd(':'))).Free -lt 4GB) {
        throw 'At least 4 GiB of free disk space is required'
    }
    $startup = Get-StartupSnapshot
    $existingOnce = Get-RegistryValue $script:OnceKey $script:RunOnceName
    if ($null -ne $existingOnce) { throw 'A RunOnce entry already exists; refusing to overwrite it' }
    $state = [pscustomobject]@{ version = 1; root = $script:InstallRoot; validation = [bool]$ValidationMode;
        bootId = Get-BootId; hash = $hash; startup = $startup;
        wasRunning = (@(Get-MonitorProcesses).Count -gt 0); status = 'preparing';
        installer = Join-Path $script:StageRoot (Split-Path -Leaf $SourceInstaller) }
    New-Item -ItemType Directory -Path $script:StageRoot | Out-Null
    # Only this user, SYSTEM and local Administrators can access staged state/logs.
    $acl = New-Object System.Security.AccessControl.DirectorySecurity
    $acl.SetAccessRuleProtection($true, $false)
    $user = [Security.Principal.WindowsIdentity]::GetCurrent().User
    foreach ($sid in @($user.Value, 'S-1-5-18', 'S-1-5-32-544')) {
        $rule = New-Object Security.AccessControl.FileSystemAccessRule(
            (New-Object Security.Principal.SecurityIdentifier($sid)), 'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow')
        $acl.AddAccessRule($rule)
    }
    Set-Acl -LiteralPath $script:StageRoot -AclObject $acl
    Save-State $state
    try {
        Copy-Item -LiteralPath $PSCommandPath -Destination (Join-Path $script:StageRoot 'resume.ps1')
        Copy-Item -LiteralPath $SourceInstaller -Destination $state.installer
        Assert-Installer $state.installer $hash
        # Journal the recoverable state before changing startup. A power loss
        # between disabling startup and writing the journal must not strand it.
        $state.status = 'queued'
        Save-State $state
        if (-not (Test-Path -LiteralPath $script:OnceKey)) { New-Item -Path $script:OnceKey | Out-Null }
        New-ItemProperty -LiteralPath $script:OnceKey -Name $script:RunOnceName -Value (Get-OnceCommand) -PropertyType String | Out-Null
        if ($startup.taskOwned -and $startup.taskEnabled) {
            Disable-ScheduledTask -TaskName $script:TaskName -TaskPath '\' | Out-Null
        }
        if ($startup.registryOwned) { Remove-ItemProperty -LiteralPath $script:RunKey -Name $script:RunName }
    } catch {
        try { Restore-Startup $startup } finally { Remove-OwnedRunOnce }
        $state.status = 'queue-failed'
        Save-State $state
        throw
    }
    Write-Output 'QUEUED. Current monitoring continues. Restart Windows without force when ready; upgrade runs at next login.'
}

function Assert-StartupSafe($State) {
    Assert-PlainPath $script:InstallRoot
    if (@(Get-UpgradeInstallers $state).Count) { throw 'Installer still active; recovery refused' }
    foreach ($name in @('.gorgona-install-backup','data\.gorgona-install-stop.json','data\.gorgona-install-resume.json')) {
        if (Test-Path -LiteralPath (Join-Path $script:InstallRoot $name)) {
            throw 'Installation files need recovery before monitoring can restart'
        }
    }
    foreach ($name in @('runtime\pythonw.exe','scripts\run_service.py','config\gorgona.yaml')) {
        if (-not (Test-Path -LiteralPath (Join-Path $script:InstallRoot $name) -PathType Leaf)) {
            throw 'Interrupted installation is incomplete; recovery refused'
        }
    }
}

function Resume-Upgrade {
    $state = Read-State
    if ($state.status -ne 'queued') { throw 'Upgrade is not queued' }
    $failure = $null
    $exitCode = $null
    $installationAttempted = $false
    try {
        if ($state.bootId -eq (Get-BootId)) { throw 'Windows has not restarted; cold upgrade refused' }
        Assert-PlainPath $script:InstallRoot
        if (@(Get-OwnedProcesses).Count -gt 0) { throw 'Installed processes are still running; upgrade refused without termination' }
        Assert-Installer $state.installer $state.hash
        $state.status = 'installing'
        Save-State $state
        $log = Join-Path $script:StageRoot 'setup.log'
        $arguments = '/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /TASKS="" /DIR="' + $script:InstallRoot + '" /LOG="' + $log + '"'
        $installationAttempted = $true
        $setup = Start-Process -FilePath $state.installer -ArgumentList $arguments -WindowStyle Hidden -PassThru
        $setup.WaitForExit()
        $exitCode = $setup.ExitCode
        if ($exitCode -ne 0) { throw "Installer failed with exit code $exitCode; inspect protected setup.log" }
        $state.status = 'installed'
    } catch {
        $failure = $_.Exception.Message
        $state.status = 'failed'
    } finally {
        try {
            if ($installationAttempted) { Assert-StartupSafe $state }
            Restore-Startup $state.startup
            Start-PreviousMonitor $state.wasRunning
            Remove-OwnedRunOnce
        } catch {
            $failure = 'Startup recovery failed: ' + $_.Exception.Message + '; original error: ' + $failure
            $state.status = 'recovery-required'
        }
        Save-State $state
    }
    if (-not $failure -and $state.wasRunning -and -not (Test-MonitorHealth)) {
        $failure = 'Installed, but startup API health did not recover; live cameras require verification'
        $state.status = 'recovery-required'
        Save-State $state
    }
    $health = if (-not $failure -and $state.wasRunning) { 'API RESPONDS' } else { 'NOT TESTED' }
    [pscustomobject]@{ installerExitCode = $exitCode; installation = $state.status; health = $health;
        failure = $failure; completedUtc = [DateTime]::UtcNow.ToString('o') } |
        ConvertTo-Json | Set-Content -LiteralPath (Join-Path $script:StageRoot 'result.json') -Encoding UTF8
    if ($failure) { throw $failure }
    Write-Output 'INSTALLED. Autostart restored. Verify live cameras, inference, logs and recordings before claiming production PASS.'
}

function Test-MonitorHealth {
        for ($attempt = 0; $attempt -lt 24; $attempt++) {
            try {
                $owners = @(Get-MonitorProcesses | ForEach-Object { $_.ProcessId })
                $listener = Get-NetTCPConnection -State Listen -LocalPort $script:Port -ErrorAction Stop
                if (-not ($listener | Where-Object {
                    $_.LocalAddress -in @('127.0.0.1','0.0.0.0') -and $_.OwningProcess -in $owners
                })) { throw 'Monitor does not own this listener' }
                $session = New-Object Microsoft.PowerShell.Commands.WebRequestSession
                Invoke-WebRequest -UseBasicParsing -Uri "http://127.0.0.1:$script:Port/api/session" -MaximumRedirection 0 -WebSession $session -TimeoutSec 3 | Out-Null
                $status = Invoke-RestMethod -Uri "http://127.0.0.1:$script:Port/api/status" -MaximumRedirection 0 -WebSession $session -TimeoutSec 3
                if ($null -ne $status.cameras) { return $true }
            } catch { }
            Start-Sleep -Seconds 2
        }
        return $false
}

function Recover-Upgrade {
    $state = Read-State
    if ($state.status -notin @('installing','recovery-required')) { throw 'No interrupted upgrade to recover' }
    Assert-StartupSafe $state
    Restore-Startup $state.startup
    Remove-OwnedRunOnce
    Start-PreviousMonitor $state.wasRunning
    if ($state.wasRunning -and -not (Test-MonitorHealth)) { throw 'Monitor readiness unconfirmed' }
    $state.status = 'startup-restored'
    Save-State $state
    Write-Output 'Startup restored. Installer result UNKNOWN. Verify installed version and recordings.'
}

function Cancel-Upgrade {
    $state = Read-State
    if ($state.status -notin @('queued','preparing','queue-failed')) { throw 'Cancellation refused after installation began. Inspect and use Recover.' }
    Restore-Startup $state.startup
    Start-PreviousMonitor $state.wasRunning
    Remove-OwnedRunOnce
    $state.status = 'cancelled'
    Save-State $state
    Write-Output 'CANCELLED. Original autostart restored; no installed files were replaced.'
}

if (-not $Library) {
    switch ($Mode) {
        'Inspect' {
            Assert-PlainPath $script:InstallRoot
            Assert-PlainPath $script:StageRoot
            $startup = Get-StartupSnapshot
            if ($Installer) {
                $hash = if ($ValidationMode) { (Get-FileHash -LiteralPath $Installer).Hash } else { $script:ExpectedHash }
                Assert-Installer $Installer $hash
            }
            [pscustomobject]@{ root = $script:InstallRoot; processes = @(Get-OwnedProcesses).Count;
                taskOwned = $startup.taskOwned; taskEnabled = $startup.taskEnabled;
                registryOwned = $startup.registryOwned; pending = (Test-Path -LiteralPath $script:StageRoot);
                rebootRequiredForLegacy = $true } | ConvertTo-Json
        }
        'Queue' { Queue-Upgrade $Installer }
        default {
            Assert-PlainPath $script:StageRoot
            $lock = [IO.File]::Open((Join-Path $script:StageRoot 'operation.lock'),
                [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
            try {
                if ($Mode -eq 'Resume') { Resume-Upgrade }
                elseif ($Mode -eq 'Recover') { Recover-Upgrade }
                else { Cancel-Upgrade }
            } finally { $lock.Dispose() }
        }
    }
}
