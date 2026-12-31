# Read-only acceptance on a clean Windows VM. Obtain the approved hashes and signer independently.
[CmdletBinding(DefaultParameterSetName='SetupOnly')]
param(
    [Parameter(Mandatory)][string]$Setup,
    [Parameter(Mandatory)][ValidatePattern('\A[0-9a-fA-F]{64}\z')][string]$Sha256,
    [Parameter(Mandatory)][ValidatePattern('\A[0-9a-fA-F]{40}\z')][string]$SignerThumbprint,
    [Parameter(Mandatory, ParameterSetName='Installed')][string]$InstalledRoot,
    [Parameter(Mandatory, ParameterSetName='Installed')][ValidatePattern('\A[0-9a-fA-F]{64}\z')][string]$ManifestSha256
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
    $inventory = Join-Path $root 'source\manifest.json'
    if ((Get-FileHash -LiteralPath $inventory).Hash -ine $ManifestSha256) {
        throw 'Installed manifest differs from the approved inventory'
    }
    $manifest = Get-Content -LiteralPath $inventory -Raw -Encoding UTF8 | ConvertFrom-Json
    if ((Get-FileHash -LiteralPath $desktop).Hash -ine $manifest.files.'desktop/GORGONA Desktop.exe' -or
        # Inno pads the PE version field with trailing spaces.
        $artifact.VersionInfo.ProductVersion.TrimEnd(' ') -cne $manifest.version) {
        throw 'Installed desktop or product version differs from the package'
    }
    $verified += 'desktop','uninstaller'
}
[pscustomobject]@{ Verified = $verified; Sha256 = $Sha256; Signer = $SignerThumbprint }
