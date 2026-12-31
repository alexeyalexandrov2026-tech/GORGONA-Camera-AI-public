param([string]$Root, [string]$BinaryRoot, [switch]$SkipCompile,
      [switch]$RcTestMode, [switch]$LifecycleTestMode, [string]$Version, [string]$OutputDir,
      [Parameter(Mandatory=$true)][string]$Inventory,
      [Parameter(Mandatory=$true)][ValidatePattern('^[a-fA-F0-9]{64}$')][string]$InventorySha256,
      [switch]$InnoLicenseConfirmed, [string]$SignerThumbprint, [string]$TimestampUrl,
      [string]$BuildPython, [switch]$VersionedStage,
      [ValidatePattern('\A[0-9A-Fa-f]{64}\z')][string]$SelfSignedSha256)
$ErrorActionPreference = 'Stop'
if ($RcTestMode -and $LifecycleTestMode) { throw 'Test modes are mutually exclusive' }
if (-not $Root) { $Root = Split-Path -Parent $PSScriptRoot }
$Root = (Resolve-Path -LiteralPath $Root).Path
if (-not $BinaryRoot) { $BinaryRoot = $Root }
$BinaryRoot = (Resolve-Path -LiteralPath $BinaryRoot).Path
$stage = [IO.Path]::GetFullPath((Join-Path $Root 'build\stage'))
if ($stage -ne (Join-Path $Root 'build\stage') -or $stage -eq $Root) { throw 'Unsafe stage path' }
if (-not $SkipCompile) {
    if ($Version -notmatch '^\d+\.\d+\.\d+$') { throw 'Pass an explicit numeric -Version to build an installer' }
    $packageVersion = (Get-Content -LiteralPath (Join-Path $Root 'desktop\package.json') -Raw | ConvertFrom-Json).version
    if ($Version -ne $packageVersion) { throw "Installer version $Version differs from Desktop $packageVersion" }
    $coreVersion = [regex]::Match((Get-Content -LiteralPath (Join-Path $Root 'src\gorgona\version.py') -Raw), '__version__ = "([^"]+)"').Groups[1].Value
    if ($Version -ne $coreVersion) { throw "Installer version $Version differs from core $coreVersion" }
    if (-not $OutputDir) { $OutputDir = Join-Path $Root 'installer\Output' }
    $OutputDir = [IO.Path]::GetFullPath($OutputDir)
    $filename = if ($RcTestMode) { "GORGONA-RC-Test-$Version.exe" } elseif ($LifecycleTestMode) { "GORGONA-Lifecycle-Test-$Version.exe" } else { "GORGONA-Setup-$Version.exe" }
    $installer = Join-Path $OutputDir $filename
    if (Test-Path -LiteralPath $installer) { throw "Refusing to overwrite existing installer: $installer" }
}
$production = -not ($SkipCompile -or $RcTestMode -or $LifecycleTestMode)
if ($SelfSignedSha256 -and (!$production -or $TimestampUrl)) {
    throw 'Pinned self-signing is exclusive to customer builds without an external timestamp service'
}
if ($production) {
    if (-not $InnoLicenseConfirmed) { throw 'Confirm distribution rights for this Inno Setup compiler' }
    if ($SignerThumbprint -notmatch '\A[0-9a-fA-F]{40}\z' -or (!$SelfSignedSha256 -and $TimestampUrl -cnotmatch '\Ahttps://[A-Za-z0-9.-]+(?::[0-9]{1,5})?(?:/[A-Za-z0-9._~/-]*)?\z')) {
        throw 'Production requires a signer thumbprint and HTTPS timestamp service'
    }
    $signTool = (Get-Command signtool.exe -CommandType Application -ErrorAction Stop).Source
    $toolSignature = Get-AuthenticodeSignature -LiteralPath $signTool
    if ($toolSignature.Status -ne 'Valid' -or $toolSignature.SignerCertificate.Subject -notmatch '(^|, )O=Microsoft Corporation(,|$)') {
        throw 'A verified Windows SDK SignTool is required'
    }
    if ($SelfSignedSha256) {
        & "$PSScriptRoot/pinned_authenticode.ps1" -CheckKey -Thumbprint $SignerThumbprint -CertificateSha256 $SelfSignedSha256
    } else {
        $signer = Get-Item -LiteralPath "Cert:\CurrentUser\My\$SignerThumbprint" -ErrorAction Stop
        if (-not $signer.HasPrivateKey -or $signer.Subject -eq $signer.Issuer -or
            $signer.NotAfter -le (Get-Date) -or $signer.NotBefore -gt (Get-Date) -or
            -not $signer.Verify() -or '1.3.6.1.5.5.7.3.3' -notin $signer.EnhancedKeyUsageList.ObjectId) {
            throw 'A valid, CA-issued code signing identity is required'
        }
    }
}
function Assert-ReleaseSignature([string]$Path) {
    if ($SelfSignedSha256) {
        & "$PSScriptRoot/pinned_authenticode.ps1" -File $Path -Thumbprint $SignerThumbprint -CertificateSha256 $SelfSignedSha256
        return
    }
    & $signTool verify /pa /all /tw $Path
    if ($LASTEXITCODE -ne 0) { throw 'Windows signature or timestamp verification failed' }
    $sig = Get-AuthenticodeSignature -LiteralPath $Path
    if ($sig.Status -ne 'Valid' -or $sig.SignerCertificate.Thumbprint -ine $SignerThumbprint -or
        $sig.SignerCertificate.Subject -eq $sig.SignerCertificate.Issuer -or
        -not $sig.TimeStamperCertificate) { throw "Unverified release signature: $Path" }
}
$dirty = & git -C $Root status --porcelain --untracked-files=all
if ($LASTEXITCODE -ne 0 -or $dirty) { throw 'Build requires a clean Git checkout' }
$head = (& git -C $Root rev-parse HEAD).Trim()
if ($LASTEXITCODE -ne 0) { throw 'Could not read source commit' }
if ($VersionedStage) {
    if ($Version -notmatch '^[0-9]+\.[0-9]+\.[0-9]+$') { throw 'Expected a numeric stage version' }
    $stage = Join-Path (Split-Path -Parent $stage) ("stage-" + $Version)
}
if (Test-Path -LiteralPath $stage) { throw 'Use a clean stage. Previous build retained.' }
$buildDir = Split-Path -Parent $stage
if ((Test-Path -LiteralPath $buildDir) -and
    ((Get-Item -LiteralPath $buildDir -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
    throw 'Unsafe build directory'
}
$desktopPackage = Join-Path $Root 'desktop\dist\GORGONA Desktop-win32-x64'
$packageManifest = Join-Path $Root 'desktop\dist\package-manifest.json'
if (-not (Test-Path -LiteralPath $packageManifest)) { throw 'Missing Desktop package manifest' }
$packageInfo = Get-Content -LiteralPath $packageManifest -Raw | ConvertFrom-Json
if (-not $Version) { $Version = $packageInfo.version }
if ($packageInfo.commit -ne $head) { throw 'Desktop package was built from a different commit' }
if ($packageInfo.version -ne $Version) { throw 'Desktop package version mismatch' }
foreach ($inputFile in @('GORGONA Desktop.exe','resources\app.asar')) {
    if (-not (Test-Path -LiteralPath (Join-Path $desktopPackage $inputFile))) { throw "Missing desktop package: $inputFile" }
}
$expectedExe = (Get-FileHash -LiteralPath (Join-Path $desktopPackage 'GORGONA Desktop.exe') -Algorithm SHA256).Hash
$expectedAsar = (Get-FileHash -LiteralPath (Join-Path $desktopPackage 'resources\app.asar') -Algorithm SHA256).Hash
if ($expectedExe -ne $packageInfo.executable_sha256 -or $expectedAsar -ne $packageInfo.archive_sha256) {
    throw 'Desktop package differs from its tested manifest'
}
# Verify every input before executing even the supplied Python interpreter.
$interpreter = 'py'
$pythonFlags = @('-3.12', '-I', '-B')
if ($BuildPython) {
    $interpreter = (Resolve-Path -LiteralPath $BuildPython).Path
    if ([IO.Path]::GetExtension($interpreter) -ine '.exe') { throw 'Expected a Python executable' }
    $pythonFlags = @('-I', '-B')
    & $interpreter @pythonFlags -c "import sys; sys.exit(sys.version_info[:2] != (3, 12))"
    if ($LASTEXITCODE -ne 0) { throw 'Select a trusted CPython 3.12 build interpreter' }
}
$approvalArgs = @()
if ($production) { $approvalArgs += '--commercial' }
& $interpreter @pythonFlags (Join-Path $Root 'scripts\stage_release.py') $Root $BinaryRoot $desktopPackage $stage $Inventory $InventorySha256 $head $Version @approvalArgs
if ($LASTEXITCODE -ne 0) { throw 'Release inventory verification failed' }
if ($production) { Assert-ReleaseSignature (Join-Path $stage 'desktop\GORGONA Desktop.exe') }
& (Join-Path $stage 'runtime\python.exe') -I -B (Join-Path $Root 'scripts\check_release_runtime.py') $stage
if ($LASTEXITCODE -ne 0) { throw 'Release runtime does not match the reviewed dependency lock' }
$license = & (Join-Path $stage 'third_party\ffmpeg\bin\ffmpeg.exe') -hide_banner -L 2>&1 | Out-String
if ($LASTEXITCODE -ne 0 -or $license -notmatch 'Lesser General Public License') { throw 'Release requires an LGPL FFmpeg build' }
Write-Host ('Staged {0:N1} MB, including LGPL FFmpeg' -f ((Get-ChildItem -LiteralPath $stage -Recurse -File | Measure-Object Length -Sum).Sum / 1MB))
if ($SkipCompile) { exit 0 }
New-Item -ItemType Directory -Path $OutputDir -Force | Out-Null
$iscc = (Get-Command iscc -ErrorAction Stop).Source
$compileDir = $OutputDir
if ($production) {
    $compileDir = Join-Path $OutputDir ('.signing-' + [guid]::NewGuid())
    New-Item -ItemType Directory -Path $compileDir | Out-Null
}
$defines = @("/DStageDir=$stage", "/DMyAppVersion=$Version", "/O$compileDir")
if ($RcTestMode) { $defines += '/DRcTestMode=1' }
if ($LifecycleTestMode) { $defines += '/DLifecycleTestMode=1' }
if ($production) {
    # Inno signs both its embedded uninstaller and the final setup executable.
    # $q and $f are literal ISCC substitutions. Pass one argument without a shell.
    $timestamp = if ($SelfSignedSha256) { '' } else { ' /tr ' + $TimestampUrl + ' /td SHA256' }
    $signCommand = '/SGorgonaRelease=$q' + $signTool.Replace('$', '$$') +
        '$q sign /sha1 ' + $SignerThumbprint + ' /fd SHA256' + $timestamp + ' $f'
    $defines += @('/DCommercialSigning=1', $signCommand)
}
& $iscc @defines (Join-Path $Root 'installer\gorgona.iss')
if ($LASTEXITCODE -ne 0) { throw 'Inno Setup compilation failed' }
if ($production) {
    $candidate = Join-Path $compileDir $filename
    Assert-ReleaseSignature $candidate
    [IO.File]::Move($candidate, $installer)
    [IO.Directory]::Delete($compileDir, $false)
}
