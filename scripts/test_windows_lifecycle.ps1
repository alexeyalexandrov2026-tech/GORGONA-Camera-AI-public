# Only on an ephemeral GitHub-hosted Windows image. Never run on a customer PC.
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
if (!$IsWindows -or $env:GITHUB_ACTIONS -ne 'true' -or $env:VM_HOST -ne 'github-hosted' -or
    $env:GITHUB_EVENT_NAME -ne 'workflow_dispatch' -or $env:GITHUB_REF -ne 'refs/heads/main') {
    throw 'Requires a disposable hosted runner on main'
}
$root = "$env:LOCALAPPDATA\Programs\GORGONA-Release-Validation"
$reg = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\{AF67466D-96F7-4EC0-9BC0-71280594D390}_is1'
$task = 'GORGONA Camera Monitor'
$runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$hashes = [ordered]@{
    '1.1.0' = 'b77091f5ef6c8929684b8b88f07b9e73447ca7ed0dfd6d33d7b823f7ccebb7ff'
    '1.2.0' = '9b0a6ec739a8217c44c578d9dec51655f7c61ad261a174fe320bef6d99623325'
}
function Test-Startup {
    $entry = (Test-Path -LiteralPath $runKey) -and
        ((Get-Item -LiteralPath $runKey).GetValueNames() -contains 'GorgonaOneCherubim')
    return [bool]($entry -or (Get-ScheduledTask -TaskName $task -ErrorAction SilentlyContinue))
}
if ((Test-Path -LiteralPath $root) -or (Test-Path $reg) -or (Test-Startup) -or
    (Get-NetTCPConnection -LocalPort 8765 -ErrorAction SilentlyContinue)) { throw 'Runner is not clean' }
foreach ($version in $hashes.Keys) {
    $file = "$env:RUNNER_TEMP\$version.exe"
    if ((Get-FileHash -LiteralPath $file).Hash -ne $hashes[$version]) { throw "Unexpected installer $version" }
    Write-Host "PASS SHA-256 $version $($hashes[$version])"
}

function Invoke-Setup([string]$File, [string]$Phase, [switch]$ExpectRollback) {
    $log = "$env:RUNNER_TEMP\$Phase.log"
    $params = @('/VERYSILENT','/SUPPRESSMSGBOXES','/NORESTART','/SP-',('/LOG="' + $log + '"'))
    $proc = Start-Process -WindowStyle Hidden -FilePath $File -ArgumentList $params -PassThru
    if (!$proc.WaitForExit(540000)) { throw "$Phase timeout" }
    Write-Host "$Phase exit $($proc.ExitCode)"
    if ($ExpectRollback) {
        if ($proc.ExitCode -ne 5 -or !(Select-String -LiteralPath $log -SimpleMatch 'gorgona.demo.yaml' -Quiet) -or
            !(Select-String -LiteralPath $log -SimpleMatch 'Rolling back' -Quiet)) {
            Select-String -LiteralPath $log -Pattern 'Rolling back|gorgona.demo.yaml|GORGONA lifecycle|Error code|preserv' |
                Select-Object -Last 8 | ForEach-Object { Write-Host $_.Line }
            throw 'Expected an installation failure during file replacement and an Inno rollback'
        }
    } elseif ($proc.ExitCode -ne 0) {
        Select-String -LiteralPath $log -Pattern 'GORGONA lifecycle|Rolling back|error code|preservation failed' |
            Select-Object -Last 6 | ForEach-Object { Write-Host $_.Line }
        throw "$Phase failed"
    }
}
function Assert-Payload([string]$Version) {
    if ((Get-ItemPropertyValue -LiteralPath $reg -Name DisplayVersion) -ne $Version) { throw 'Registry version' }
    $inventory = Get-Content "$root\source\manifest.json" -Raw | ConvertFrom-Json -AsHashtable
    $commits = @{
        '1.1.0' = '920db269640d1a8593a05af5c88aa965f0cd3d4c'
        '1.2.0' = 'f32dc33ae8b591129e30bb946b91527cc9d9a69c'
    }
    if ($inventory.commit -ne $commits[$Version] -or $inventory.version -ne $Version) { throw 'Source revision changed' }
    $count = 0
    foreach ($entry in $inventory.files.GetEnumerator()) {
        if ($entry.Key -in 'config/gorgona.yaml','config/.env') { continue }
        if ((Get-FileHash -LiteralPath (Join-Path $root $entry.Key)).Hash -ne $entry.Value) {
            throw "Payload mismatch $($entry.Key)"
        }
        $count++
    }
    if ($count -lt 7000) { throw 'Incomplete inventory' }
    $probe = 'import sys,pathlib; r=pathlib.Path(sys.argv[1]); sys.path.insert(0,str(r/"src")); from gorgona.service import autostart; sys.exit(0 if any(autostart.owned_status(r)) else 1)'
    & "$root\runtime\python.exe" -I -B -c $probe $root
    if ($LASTEXITCODE -ne 0) { throw 'Autostart does not belong to this installation' }
    Write-Host "PASS $Version registry, $count immutable files and owned autostart"
}
function Assert-Data {
    foreach ($entry in $markers.GetEnumerator()) {
        if ((Get-FileHash -LiteralPath "$root\$($entry.Key)").Hash -ne $entry.Value) { throw 'User data changed' }
    }
    if ((Test-Path "$root\.gorgona-install-backup") -or (Test-Path "$root\data\.gorgona-install-*.json")) {
        throw 'Incomplete installation transaction'
    }
    Write-Host 'PASS user configuration, environment, recording marker and transaction cleanup'
}
function Wait-Gateway([string]$Version, [int]$Previous) {
    $reason = 'worker or version mismatch'
    $deadline = [datetime]::UtcNow.AddMinutes(3)
    $url = 'http://127.0.0.1:8765'
    do {
        Start-Sleep -Seconds 2
        try {
            $pulse = Get-Content "$root\data\heartbeat.json" -Raw | ConvertFrom-Json
            $worker = Get-Process -Id $pulse.pid
            if ($worker.Id -eq $Previous -or $worker.Path -ne "$root\runtime\pythonw.exe" -or
                [DateTimeOffset]::UtcNow.ToUnixTimeSeconds() - $pulse.time -gt 15) { continue }
            $null = Invoke-RestMethod "$url/api/session" -SessionVariable web -TimeoutSec 5 -NoProxy
            $state = Invoke-RestMethod "$url/api/status" -WebSession $web -TimeoutSec 5 -NoProxy
            if ($state.version -ne $Version -or $state.cameras.Count -ne 0) { continue }
            if ($Version -eq '1.2.0' -and
                (Invoke-WebRequest "$url/" -WebSession $web -TimeoutSec 5 -NoProxy).Content -notmatch 'id="camera-pick"') {
                throw 'Missing camera wizard'
            }
            Write-Host "PASS $Version live worker, heartbeat, dashboard API and empty camera list"
            return $worker.Id
        } catch { $reason = $_.Exception.GetType().Name }
    } while ([datetime]::UtcNow -lt $deadline)
    $pulseExists = Test-Path "$root\data\heartbeat.json"
    $listen = [bool](Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue)
    throw "Gateway $Version unavailable ($reason), pulse=$pulseExists, listener=$listen"
}

$base = "$env:RUNNER_TEMP\1.1.0.exe"
$next = "$env:RUNNER_TEMP\1.2.0.exe"
Invoke-Setup $base 'install'
Assert-Payload '1.1.0'
$null = Start-Process -WindowStyle Hidden -FilePath "$root\runtime\pythonw.exe" -WorkingDirectory $root -ArgumentList ('"' + $root + '\scripts\run_service.py"')
$first = Wait-Gateway '1.1.0' 0

$markers = @{}
$null = New-Item -ItemType Directory -Force -Path "$root\data\clips"
foreach ($name in 'config\gorgona.yaml','config\.env','data\clips\preserve.test') {
    [IO.File]::AppendAllText("$root\$name", [Environment]::NewLine + '# ' + [guid]::NewGuid() + [Environment]::NewLine)
    $markers[$name] = (Get-FileHash -LiteralPath "$root\$name").Hash
}

# Force a late write failure after setup has swapped the managed directories.
$demo = "$root\config\gorgona.demo.yaml"
Move-Item -LiteralPath $demo -Destination "$demo.hold"
$null = New-Item -ItemType Directory -Path $demo
try {
    Invoke-Setup $next 'fault' -ExpectRollback
} finally {
    [IO.Directory]::Delete($demo, $false)
    Move-Item -LiteralPath "$demo.hold" -Destination $demo
}
Assert-Payload '1.1.0'
Assert-Data
$recovered = Wait-Gateway '1.1.0' $first
Write-Host 'PASS automatic rollback and monitoring recovery'
Invoke-Setup $next 'upgrade'
Assert-Payload '1.2.0'
Assert-Data
$updated = Wait-Gateway '1.2.0' $recovered
Write-Host 'PASS in-place upgrade and camera wizard'
Invoke-Setup "$root\unins000.exe" 'uninstall'
Assert-Data
if ((Test-Startup) -or (Test-Path $reg) -or (Test-Path "$root\runtime\python.exe") -or
    (Test-Path "$root\desktop\GORGONA Desktop.exe") -or (Get-Process | Where-Object { $_.Id -eq $updated }) -or
    (Get-NetTCPConnection -State Listen -LocalPort 8765 -ErrorAction SilentlyContinue)) {
    throw 'Uninstall left a running component or registration'
}
Write-Host 'PASS uninstall, startup removal and data retention'
