# Compile only the installer script and minimal fixture, never emit or run an installer.
param([string]$StageDir, [string]$Compiler)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
if (-not $Compiler) {
    $Compiler = (Get-Command iscc.exe -ErrorAction SilentlyContinue | Select-Object -First 1).Source
    if (-not $Compiler) {
        $Compiler = Join-Path ${env:ProgramFiles(x86)} 'Inno Setup 6\ISCC.exe'
    }
}
if (-not (Get-Command $Compiler -ErrorAction SilentlyContinue)) {
    throw 'ISCC is required for the installer checks. Provide -Compiler with its full path.'
}
if (-not $StageDir) {
    if (-not $env:RUNNER_TEMP) { throw 'Outside CI, supply a prepared minimal fixture with -StageDir.' }
    $StageDir = Join-Path $env:RUNNER_TEMP ('gorgona-iscc-' + [guid]::NewGuid())
    foreach ($file in @('LICENSE','src\gorgona\service\lifecycle.py','config\gorgona.demo.yaml')) {
        $dest = Join-Path $StageDir $file
        New-Item -ItemType Directory -Path (Split-Path -Parent $dest) -Force | Out-Null
        Copy-Item -LiteralPath (Join-Path $root $file) -Destination $dest
    }
    Copy-Item -LiteralPath (Join-Path $root 'config\gorgona.distribution.yaml') -Destination (Join-Path $StageDir 'config\gorgona.yaml')
    Set-Content -LiteralPath (Join-Path $StageDir 'config\.env.example') -Value '# test'
}
$StageDir = (Resolve-Path -LiteralPath $StageDir).Path
$iss = Join-Path $root 'installer\gorgona.iss'
foreach ($mode in @('release','rc','lifecycle','both','unsigned','mixed')) {
    $flags = @('/O-', "/DStageDir=$StageDir")
    if ($mode -in @('rc','both')) { $flags += '/DRcTestMode=1' }
    if ($mode -in @('lifecycle','both','mixed')) { $flags += '/DLifecycleTestMode=1' }
    if ($mode -in @('release','mixed')) {
        # /O- checks the signing directive with no output. No signing credentials in CI.
        $flags += @('/DCommercialSigning=1', '/SGorgonaRelease=signtool.exe verify /pa /all /tw $f')
    }
    # Windows PowerShell 5 turns native stderr into terminating errors under Stop.
    # Capture diagnostics and evaluate the compiler exit status explicitly.
    $previous = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        $log = & $Compiler @flags $iss 2>&1 | Out-String
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previous
    }
    if ($mode -eq 'both') {
        if ($code -eq 0 -or ($log -replace '\s+', ' ') -notmatch 'Test modes are mutually exclusive') { throw $log }
    } elseif ($mode -eq 'unsigned') {
        if ($code -eq 0 -or ($log -replace '\s+', ' ') -notmatch 'Commercial builds require') { throw $log }
    } elseif ($mode -eq 'mixed') {
        if ($code -eq 0 -or ($log -replace '\s+', ' ') -notmatch 'Commercial signing is incompatible') { throw $log }
    } elseif ($code -ne 0) { throw $log }
    Write-Output "Expected result for $mode (ISCC $code)"
}
exit 0
