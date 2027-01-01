# Only on an ephemeral GitHub-hosted Windows image. Never run on a customer PC.
param([switch]$Customer, [switch]$Upgrade, [switch]$Windows11)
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
    '1.2.2' = 'ab668e9de72b38d0d844ae30bfb977a9eba5701c4318d0fff4adb4de8634cfd8'
}
function Assert-NoRoot {
    foreach ($store in 'CurrentUser','LocalMachine') {
        if (Test-Path -LiteralPath "Cert:\$store\Root\$($release.thumbprint)") { throw 'Unexpected publisher trust' }
    }
}
if ($Customer) {
    $release = Get-Content "$PSScriptRoot/customer_release.json" -Raw | ConvertFrom-Json
    $root = "$env:LOCALAPPDATA\Programs\GORGONA"
    $reg = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\{7C4F2E19-9B3D-4A61-9C2E-1A2B3C4D5E6F}_is1'
    $hashes = @{ $release.version = $release.sha256 }
    $receipts = @{ $release.version = $release }
    if ($Upgrade) {
        $previous = $release.previous
        if ($previous.pin -ne $release.pin -or $previous.thumbprint -ne $release.thumbprint) {
            throw 'Unexpected publisher change'
        }
        $hashes[$previous.version] = $previous.sha256
        $receipts[$previous.version] = $previous
    }
    Assert-NoRoot
    function Get-Verification([string]$Version) {
        $entry = $receipts[$Version]
        return @{
            Setup = "$env:RUNNER_TEMP\$Version.exe"
            SignerThumbprint = $entry.thumbprint
            SelfSignedSha256 = $entry.pin
            Sha256 = $entry.sha256
        }
    }
    foreach ($v in $hashes.Keys) {
        $verify = Get-Verification $v
        $null = & "$PSScriptRoot/verify_windows_release.ps1" @verify
    }
    Write-Host 'PASS pinned customer setup signature without root installation'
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
    if ($ExpectRollback) {
        # The last rename precedes Inno's checksum pass. Wait for the first
        # replacement file as proof that PrepareToInstall has actually completed.
        $limit = [DateTime]::UtcNow.AddMinutes(4)
        $saved = "$root\.gorgona-install-backup\config\gorgona.demo.yaml"
        $newFile = "$root\desktop\chrome_100_percent.pak"
        while (!(Test-Path -LiteralPath $saved -PathType Leaf) -or
               !(Test-Path -LiteralPath $newFile -PathType Leaf)) {
            if ($proc.HasExited -or [DateTime]::UtcNow -ge $limit) {
                Select-String -LiteralPath $log -Pattern 'PrepareToInstall|GORGONA lifecycle|Error code|preserv|Cannot verify|Partial backup|Could not restore' |
                    Select-Object -Last 15 | ForEach-Object { Write-Host $_.Line }
                Write-Host "Before injection: exited=$($proc.HasExited), backup=$(Test-Path $saved), new=$(Test-Path $newFile)"
                throw 'Setup did not reach verified file replacement'
            }
            Start-Sleep -Milliseconds 100
        }
        $null = New-Item -ItemType Directory -Path "$root\config\gorgona.demo.yaml"
        Write-Host 'PASS injected a blocked file destination during file replacement after verified preservation'
    }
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
    $manifestHashes = @{
        '1.1.0' = '5C0A9DB06F6139C3C27E918D3BA08FB665B89058906E643A98BABF355F4B5455'
        '1.2.2' = '8DBB024CD5D08CF7425E7F209B13FFED4A4033922FD30E5C6F2C4A3B095D766F'
    }
    if ($Customer) {
        $entry = $receipts[$Version]
        $verify = Get-Verification $Version
        $manifestHashes[$Version] = $entry.manifest
        Assert-NoRoot
        $proof = & "$PSScriptRoot/verify_windows_release.ps1" @verify -InstalledRoot $root -ManifestSha256 $entry.manifest
        Write-Host "PASS $($proof.Mode) $($proof.Verified -join ', ')"
    }
    if ((Get-FileHash -LiteralPath "$root\source\manifest.json").Hash -ne $manifestHashes[$Version]) {
        throw 'Unexpected payload manifest'
    }
    $inventory = Get-Content "$root\source\manifest.json" -Raw | ConvertFrom-Json -AsHashtable
    $commits = @{
        '1.1.0' = '920db269640d1a8593a05af5c88aa965f0cd3d4c'
        '1.2.2' = '912c82a0bff5a1f23f5a30f1929912501462a731'
    }
    if ($Customer) { $commits[$Version] = $receipts[$Version].commit }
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
            $login = Invoke-RestMethod "$url/api/session" -SessionVariable web -TimeoutSec 5 -NoProxy
            $state = Invoke-RestMethod "$url/api/status" -WebSession $web -TimeoutSec 5 -NoProxy
            if ($state.version -ne $Version -or $state.cameras.Count -ne 0) { continue }
            if (($Customer -or $Version -eq '1.2.2') -and
                (Invoke-WebRequest "$url/" -WebSession $web -TimeoutSec 5 -NoProxy).Content -notmatch 'id="camera-pick"') {
                throw 'Missing camera wizard'
            }
            if ($Customer) {
                if ($Version -eq $release.version) {
                    $headers = @{ 'X-Gorgona-Token' = $login.csrf }
                    $argsPair = @{ Method = 'POST'; WebSession = $web; NoProxy = $true; Headers = $headers
                        ContentType = 'application/json'; TimeoutSec = 20 }
                    $pair = Invoke-RestMethod "$url/api/phone-pair/start" @argsPair -Body '{"live":true}'
                    if ($pair.url -notmatch '#[A-Za-z0-9_-]{87}\.') { throw 'Missing live pairing key' }
                    if (!$pair.qr -or $pair.seconds -ne 300 -or !$pair.url.StartsWith('https://')) {
                        throw 'Pairing QR or expiry missing'
                    }
                    $body = @{ticket = $pair.ticket} | ConvertTo-Json
                    $cancelled = Invoke-RestMethod "$url/api/phone-pair/cancel" @argsPair -Body $body
                    if (!$cancelled.cancelled) { throw 'Could not cancel pairing' }
                    Write-Host 'PASS packaged live QR creation and cancellation'
                }
                $archive = "$env:RUNNER_TEMP\source-check.zip"
                Invoke-WebRequest "$url/api/source" -WebSession $web -TimeoutSec 15 -NoProxy -OutFile $archive
                $manifest = Get-Content "$root\source\manifest.json" -Raw | ConvertFrom-Json -AsHashtable
                if ((Get-FileHash $archive).Hash -ne $manifest.source_sha256) { throw 'Source download mismatch' }
                Write-Host 'PASS source download SHA-256'
            }
            Write-Host "PASS $Version live worker, heartbeat, dashboard API and empty camera list"
            return $worker.Id
        } catch { $reason = $_.Exception.GetType().Name }
    } while ([datetime]::UtcNow -lt $deadline)
    $pulseExists = Test-Path "$root\data\heartbeat.json"
    $listen = [bool](Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue)
    throw "Gateway $Version unavailable ($reason), pulse=$pulseExists, listener=$listen"
}

$from = if ($Customer -and $Upgrade) { $previous.version } elseif ($Customer) { $release.version } else { '1.1.0' }
$to = if ($Customer) { $release.version } else { '1.2.2' }
$base = "$env:RUNNER_TEMP\$from.exe"
$next = "$env:RUNNER_TEMP\$to.exe"
Invoke-Setup $base 'install'
Assert-Payload $from
$null = Start-Process -WindowStyle Hidden -FilePath "$root\runtime\pythonw.exe" -WorkingDirectory $root -ArgumentList ('"' + $root + '\scripts\run_service.py"')
$first = Wait-Gateway $from 0
$phoneFailed = $false
if ($Customer -and !$Upgrade -and !$Windows11) {
    & node "$PSScriptRoot/test_installed_phone.cjs" "$env:RUNNER_TEMP/phone-test/package" "$root\runtime\python.exe"
    $phoneFailed = $LASTEXITCODE -ne 0
}

$markers = @{}
$null = New-Item -ItemType Directory -Force -Path "$root\data\clips"
foreach ($name in 'config\gorgona.yaml','config\.env','data\clips\preserve.test','docs\customer.test','config\customer.test') {
    [IO.File]::AppendAllText("$root\$name", [Environment]::NewLine + '# ' + [guid]::NewGuid() + [Environment]::NewLine)
    $markers[$name] = (Get-FileHash -LiteralPath "$root\$name").Hash
}

if ($Customer) {
    $marker = "$root\src\rollback-$([guid]::NewGuid()).test"
    [IO.File]::WriteAllText($marker, [guid]::NewGuid().ToString())
    $markerHash = (Get-FileHash -LiteralPath $marker).Hash
}
Invoke-Setup $next 'fault' -ExpectRollback
Assert-Payload $from
Assert-Data
$recovered = Wait-Gateway $from $first
if ($Customer) {
    if ((Get-FileHash -LiteralPath $marker).Hash -ne $markerHash) { throw 'Managed tree was not restored' }
    Remove-Item -LiteralPath $marker
    Write-Host 'PASS unique pre-failure file restored in managed directory'
}
Write-Host 'PASS automatic rollback and monitoring recovery'
Invoke-Setup $next 'upgrade'
Assert-Payload $to
Assert-Data
$updated = Wait-Gateway $to $recovered
if ($Customer -and $Upgrade) { Write-Host "PASS customer upgrade $from to $to and camera wizard" }
elseif ($Customer) { Write-Host 'PASS in-place repair and camera wizard' }
else { Write-Host 'PASS in-place upgrade and camera wizard' }
Invoke-Setup "$root\unins000.exe" 'uninstall'
Assert-Data
if ((Test-Startup) -or (Test-Path $reg) -or (Test-Path "$root\runtime\python.exe") -or
    (Test-Path "$root\desktop\GORGONA Desktop.exe") -or (Get-Process | Where-Object { $_.Id -eq $updated }) -or
    (Get-NetTCPConnection -State Listen -LocalPort 8765 -ErrorAction SilentlyContinue)) {
    throw 'Uninstall left a running component or registration'
}
if ($Customer) { Assert-NoRoot }
Write-Host 'PASS uninstall, startup removal and data retention'
if ($phoneFailed) { throw 'Installed phone pairing or Push delivery failed' }
