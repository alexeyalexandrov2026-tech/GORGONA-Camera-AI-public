# Read-only acceptance on a clean Windows VM. Obtain both pins independently.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Setup,
    [Parameter(Mandatory)][ValidatePattern('\A[0-9a-fA-F]{64}\z')][string]$Sha256,
    [Parameter(Mandatory)][ValidatePattern('\A[0-9a-fA-F]{40}\z')][string]$SignerThumbprint,
    [string]$InstalledRoot
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

function Assert-Publisher([string]$File) {
    $sig = Get-AuthenticodeSignature -LiteralPath $File
    if ($sig.Status -ne 'Valid' -or $sig.SignatureType -ne 'Authenticode' -or
        !$sig.TimeStamperCertificate -or !$sig.SignerCertificate -or
        $sig.SignerCertificate.Subject -eq $sig.SignerCertificate.Issuer -or
        $sig.SignerCertificate.Thumbprint -ine $SignerThumbprint) {
        throw "Publisher, Windows trust or timestamp check failed for $File"
    }
    & $tool verify /pa /all /tw $File | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "SignTool rejected $File or issued a warning" }
}

$artifact = Get-Item -LiteralPath $Setup
if ($artifact.Extension -ine '.exe' -or $artifact.PSIsContainer -or
    (Get-FileHash -LiteralPath $artifact.FullName -Algorithm SHA256).Hash -ine $Sha256) {
    throw 'Installer digest or type mismatch'
}
$tool = (Get-Command signtool.exe -CommandType Application -ErrorAction Stop).Source
$toolProof = Get-AuthenticodeSignature -LiteralPath $tool
if ($toolProof.Status -ne 'Valid' -or $toolProof.SignerCertificate.Subject -notmatch '(^|, )O=Microsoft Corporation(,|$)') {
    throw 'Install the signed Windows SDK SignTool'
}
Assert-Publisher $artifact.FullName
$verified = @('setup')
if ($PSBoundParameters.ContainsKey('InstalledRoot')) {
    $root = (Resolve-Path -LiteralPath $InstalledRoot).ProviderPath
    $desktop = Join-Path $root 'desktop\GORGONA Desktop.exe'
    $uninstallers = @(Get-ChildItem -LiteralPath $root -File -Filter 'unins*.exe')
    if ($uninstallers.Count -ne 1) { throw 'Expected exactly one installed uninstaller' }
    Assert-Publisher $desktop
    Assert-Publisher $uninstallers[0].FullName
    $manifest = Get-Content -LiteralPath (Join-Path $root 'source\manifest.json') -Raw | ConvertFrom-Json
    if ((Get-FileHash -LiteralPath $desktop).Hash -ine $manifest.files.'desktop/GORGONA Desktop.exe' -or
        $artifact.VersionInfo.ProductVersion -ne $manifest.version) {
        throw 'Installed desktop or product version differs from the package'
    }
    $verified += 'desktop','uninstaller'
}
[pscustomobject]@{ Verified = $verified; Sha256 = $Sha256; Signer = $SignerThumbprint }
